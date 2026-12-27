"""Saves what the pilots and ATC say, while REC is on in the bot's map (8090).

Off by default, and on until it is turned off; a restart of the bot keeps it. All
players are told in the game (monitor.py). ATIS is saved as text only.

One small file for each call, in `debrief/voice/`: the packets as they came from
SRS or went to it, so it is exactly what was heard. The radio log names the file
(`sound`). To remove a recording, delete the file: the call then has text only.
"""

from __future__ import annotations

import json
import queue
import re
import threading
import time
from fractions import Fraction
from pathlib import Path
from typing import Callable

FOLDER = "voice"  # in the folder of the debriefs
RATE = 48000  # Opus counts its time in this, whatever was recorded
NAME = re.compile(r"\d{8}-\d{6}-\d{3}_[a-z0-9-]+\.ogg")

ON_TEXT = ("NOTE: We are recording today.\n"
           "What you say to ATC is saved as sound, for replay and debugging.\n"
           "If you don't want that, please leave the server or don't call ATC.")
OFF_TEXT = "Recording is now off. What you say to ATC is no longer saved."


def packet_samples(packet: bytes) -> int:
    """How long an Opus packet lasts, from its first bytes (RFC 6716, 3.1)."""
    config, code = packet[0] >> 3, packet[0] & 3
    if config < 12:
        frame = (480, 960, 1920, 2880)[config % 4]
    elif config < 16:
        frame = (480, 960)[config % 2]
    else:
        frame = (120, 240, 480, 960)[config % 4]
    count = 1 if code == 0 else 2 if code < 3 else (
        packet[1] & 63 if len(packet) > 1 else 0)
    return frame * count


def write_ogg(path: Path, packets: list[bytes]) -> None:
    """The packets of one call as an Ogg file, that a browser can play."""
    import av  # here, as the radar and the viewer need the rest only

    part = path.with_suffix(".part")
    with av.open(str(part), "w", format="ogg") as file:
        stream = file.add_stream("libopus", rate=RATE)
        stream.layout = "mono"
        at = 0
        for data in packets:
            packet = av.Packet(data)
            packet.stream = stream
            packet.time_base = Fraction(1, RATE)
            packet.pts = packet.dts = at
            packet.duration = packet_samples(data)
            at += packet.duration
            file.mux(packet)
    part.replace(path)  # the viewer never sees half a file


class AtcClip:
    """The sound of one ATC call and its line in the radio log.

    The sound is saved when the call goes on the air, in another thread: before the
    line is written, or long after it when the channel is busy. A call that is
    cancelled while it waits gets none.
    """

    def __init__(self, recorder: "VoiceRecorder", agency: str):
        self.recorder, self.agency = recorder, agency
        self._sound: dict = {}
        self._entry: dict | None = None

    # Both first leave their own part and then look for the other one, so
    # whoever comes last completes the line.
    def on_air(self, packets: list[bytes]) -> None:
        began = time.time()
        name = self.recorder.save(f"atc {self.agency}", packets, began)
        if name:
            self._sound = {"sound": name, "said_at": round(began, 2),
                           "seconds": round(sum(map(packet_samples, packets))
                                            / RATE, 1)}
            if self._entry is not None:
                self._entry.update(self._sound)

    def log_line(self, entry: dict) -> None:
        # All keys now: the line may be read while it is completed.
        entry.update(sound="", said_at=0.0, seconds=0.0)
        self._entry = entry
        entry.update(self._sound)


class VoiceRecorder:
    """The REC switch and the files. A failure never reaches the radio."""

    def __init__(self, folder: Path, log: Callable[[str], None] = print,
                 switch: Path | None = None):
        self.folder = Path(folder)
        self.log = log
        # Exists while REC is on.
        self._switch = Path(switch or self.folder / "rec.json")
        self._queue: queue.Queue = queue.Queue()
        self.since = 0.0  # when REC was turned on; 0: it is off
        self.saved = 0  # calls since then
        try:
            self.since = float(json.loads(self._switch.read_text())["since"])
            self.saved = sum(path.stat().st_mtime >= self.since
                             for path in self.folder.glob("*.ogg"))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as error:
            log(f"[!] cannot read {self._switch.name}, REC is off: {error}")
        threading.Thread(target=self._run, daemon=True, name="atc-rec").start()

    @property
    def on(self) -> bool:
        return self.since > 0

    def turn(self, on: bool) -> None:
        """Raises OSError when that cannot be saved; then nothing changes."""
        if on == self.on:
            return
        if on:
            self.folder.mkdir(parents=True, exist_ok=True)
            now = time.time()
            self._switch.write_text(json.dumps({"since": now}))
            self.saved, self.since = 0, now
        else:
            self._switch.unlink(missing_ok=True)
            self.since = 0.0
        self.log(f"REC {'ON' if on else 'OFF'}")

    def payload(self) -> dict:
        return {"on": self.on, "since": self.since, "saved": self.saved}

    def save(self, who: str, packets: list[bytes], began: float) -> str:
        """Save a call; gives the name of its file, "" if it is not recorded.

        Not a call that began before REC was turned on.
        """
        if not self.on or began < self.since or not packets:
            return ""
        slug = re.sub(r"[^a-z0-9]+", "-", who.lower()).strip("-") or "unknown"
        name = (time.strftime("%Y%m%d-%H%M%S", time.localtime(began))
                + f"-{int(began * 1000) % 1000:03d}_{slug}.ogg")
        self._queue.put((name, packets))
        return name

    def _run(self) -> None:
        while True:
            name, packets = self._queue.get()
            try:
                write_ogg(self.folder / name, packets)
                self.saved += 1
            except Exception as error:  # noqa: BLE001 - only the sound is lost
                self.log(f"[!] could not save {name}: "
                         f"{type(error).__name__}: {error}")
            finally:
                self._queue.task_done()
