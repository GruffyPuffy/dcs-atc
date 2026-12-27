"""Minimal headless SRS client: TCP sync + UDP voice receive, Opus -> PCM.

Protocol references:
- ciribob/DCS-SimpleRadioStandalone Common/Network/Client/TCPClientHandler.cs
- ciribob/DCS-SimpleRadioStandalone Common/Models/UDPVoicePacket.cs
- wrycu/srs_recorder srs.py (independent Python implementation)
"""

import json
import re
import socket
import struct
import threading
import time
import traceback
import uuid

import av
import numpy as np

GUID_LENGTH = 22
PACKET_HEADER_LENGTH = 6  # packet length + audio length + freq part length
FREQUENCY_SEGMENT_LENGTH = 10  # double freq + modulation + encryption
FIXED_PACKET_LENGTH = 4 + 8 + 1 + GUID_LENGTH + GUID_LENGTH

# SRS gives unit ids from here to people who are not in an aircraft.
NOT_AN_AIRCRAFT = 100_000_000

MSG_UPDATE = 0
MSG_PING = 1
MSG_SYNC = 2
MSG_RADIO_UPDATE = 3
MSG_SERVER_SETTINGS = 4
MSG_CLIENT_DISCONNECT = 5
MSG_VERSION_MISMATCH = 6
MSG_EAM_PW = 7
MSG_EAM_DC = 8

MODULATION_DISABLED = 3

# Minimum quiet interval requested after an ATC transmission. The answer
# interval is a single bounded turn-taking pause; it is not added to 2s.
_RUNWAY_CLEARANCE = re.compile(
    r"\bcleared (?:to land|touch and go|for takeoff)|\bline up and wait")
_ENDS_CLEARANCE = re.compile(r"\bgo around\b|\bvacate immediately\b")
OVERTAKEN_S = 5.0  # the longest it takes to make a call into audio
NORMAL_TX_GAP_SECONDS = 2.0


def new_guid() -> str:
    # SRS ShortGuid: 22-char ASCII, base64-ish without padding chars
    return uuid.uuid4().hex[:22]


class SrsClient:
    """Connects to an SRS server as a spectator-ish client and yields PCM audio
    per source and frequency. EAM password lets it transmit/receive without DCS
    running."""

    def __init__(self, host: str, port: int, name: str, freqs_hz: list[float],
                 eam_password: str | None = None, coalition: int = 0,
                 ignore_guids: set[str] | None = None):
        self.host = host
        self.port = port
        self.name = name
        self.freqs_hz = freqs_hz
        self.eam_password = eam_password
        self.coalition = coalition
        self.guid = new_guid()
        self.unit_id = 100000  # arbitrary non-zero, like ExternalAudioClient
        # GUIDs whose audio this client must ignore. The bot runs several SRS
        # clients (one per agency + ATIS); each must ignore the *others'*
        # transmissions, or it hears the bot's own radio and answers it —
        # a runaway echo loop.
        self.ignore_guids: set[str] = set(ignore_guids or ())

        self._tcp: socket.socket | None = None
        self._udp: socket.socket | None = None
        # SRS can deliver overlapping transmitters on one frequency. Opus state
        # belongs to the source client, so never decode packets from different
        # GUIDs through one decoder/resampler.
        self._decoders: dict[str, tuple[object, object]] = {}
        self._tx_queue: list[tuple[float, list[bytes], float, bool]] = []
        self._tx_metadata: dict[int, tuple[str, float]] = {}
        self._tx_on_air: dict[int, object] = {}  # see `transmit`
        self._tx_lock = threading.Lock()
        self._tx_not_before: dict[float, float] = {}
        self._clearance_ended: dict[str, float] = {}  # callsign -> when
        self._tx_thread = None
        self._udp_ready = threading.Event()
        self._running = False
        self._packet_id = 0

        # Active PCM is isolated by frequency and SRS source GUID.
        self.audio: dict[tuple[float, str], list[bytes]] = {}
        # The same as it came in, for the recorder.
        self._packets: dict[tuple[float, str], list[bytes]] = {}
        # The UDP reader appends packets while the watchdog closes streams.
        # Protect all receive-stream maps as one state transition.
        self._rx_lock = threading.Lock()
        self._frequencies = {round(freq) for freq in freqs_hz}
        self.clients: dict[str, dict] = {}
        self._tuned: dict[str, list[float]] = {}  # last known, see tuned()
        self._units: dict[str, int] = {}  # the same, see seats()
        self._squawks: dict[str, dict] = {}  # and transponders()
        self.on_transmission_start = None  # callable(freq, client_name)
        self.on_transmission_end = None  # callable(freq, client_name, pcm, duration)
        # callable(freq, client_name, opus_packets, duration), just before it
        self.on_transmission_packets = None
        self.on_tx_event = None  # callable(event, freq, label, elapsed_seconds)

        self._stream_start: dict[float, float] = {}
        self._source_stream_start: dict[tuple[float, str], float] = {}
        self._source_stream_client: dict[tuple[float, str], str] = {}
        self._source_last_rx: dict[tuple[float, str], float] = {}
        self._watchdog = None
        self._voice_ready_printed = False

    # ---------- TCP ----------

    def _radio_info(self) -> dict:
        radios = [{
            "enc": False, "encKey": 0, "freq": 1.0, "modulation": MODULATION_DISABLED,
            "secFreq": 0.0, "retransmit": False,
        } for _ in range(11)]
        for i, freq in enumerate(self.freqs_hz):
            radios[i + 1].update({"freq": float(freq), "modulation": 0})  # AM
        return {
            "radios": radios,
            "unit": "ATC-Bot",
            "unitId": self.unit_id,
            "iff": {"control": 0, "mode1": 0, "mode3": 0, "mode4": False,
                    "mic": -1, "status": 0},
            "ambient": {"vol": 0.0, "abType": ""},
        }

    def _send(self, msg_type: int, extra: dict | None = None) -> None:
        message = {
            "Client": {
                "ClientGuid": self.guid,
                "Name": self.name,
                "Seat": 0,
                "Coalition": self.coalition,
                "RadioInfo": self._radio_info(),
                "LatLngPosition": {"lat": 0.0, "lng": 0.0, "alt": 0.0},
            },
            "MsgType": msg_type,
            "Version": "2.4.1.0",
        }
        if extra:
            message.update(extra)
        self._tcp.sendall(
            json.dumps(message, separators=(",", ":")).encode() + b"\n")

    def _tcp_loop(self) -> None:
        buffer = b""
        while self._running:
            try:
                data = self._tcp.recv(65536)
            except OSError:
                break
            if not data:
                break
            buffer += data
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if line.strip():
                    self._handle_tcp(line)

    def _handle_tcp(self, line: bytes) -> None:
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            return
        msg_type = parsed.get("MsgType")
        if msg_type == MSG_SYNC:
            if self.eam_password:
                self._send(MSG_EAM_PW, {"ExternalAWACSModePassword": self.eam_password})
            self._send(MSG_RADIO_UPDATE)
        elif msg_type == MSG_EAM_PW:
            coalition = (parsed.get("Client") or {}).get("Coalition", 0)
            if coalition:
                print(f"[srs] EAM authenticated, coalition={coalition}")
                self.coalition = coalition
            else:
                print("[srs] EAM authentication failed (coalition=0); "
                      "continuing as spectator — receiving may be limited")
        elif msg_type == MSG_EAM_DC:
            print("[srs] EAM authentication FAILED")
        elif msg_type == MSG_VERSION_MISMATCH:
            print("[srs] version mismatch with server")
        elif msg_type in (MSG_UPDATE, MSG_RADIO_UPDATE):
            client = parsed.get("Client") or {}
            if client.get("ClientGuid"):
                self.clients[client["ClientGuid"]] = client
        elif msg_type == MSG_CLIENT_DISCONNECT:
            client = parsed.get("Client") or {}
            self.clients.pop(client.get("ClientGuid"), None)

    # ---------- UDP voice ----------

    def _udp_loop(self) -> None:
        self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp.settimeout(0.5)
        # first ping: our 22-byte GUID, server replies with its own 22 bytes
        self._udp.sendto(self.guid.encode(), (self.host, self.port))
        while self._running:
            try:
                message, _ = self._udp.recvfrom(65535)
            except socket.timeout:
                self._udp.sendto(self.guid.encode(), (self.host, self.port))
                continue
            except OSError:
                break
            if len(message) == GUID_LENGTH:
                if not self._voice_ready_printed:
                    self._voice_ready_printed = True
                    print("[srs] UDP voice link ready")
                self._udp_ready.set()
                continue
            if len(message) > PACKET_HEADER_LENGTH + FIXED_PACKET_LENGTH:
                try:
                    self._handle_voice(message)
                except Exception:
                    print("[srs] error processing UDP voice packet; continuing")
                    traceback.print_exc()

    def _handle_voice(self, message: bytes) -> None:
        try:
            packet = decode_voice_packet(message)
        except Exception:
            return
        if packet is None or not packet["audio_part1_bytes"]:
            return
        # Drop our own clients' transmissions (the other agency/ATIS clients run
        # by this bot). Without this the bot hears its own radio and answers it.
        if packet.get("original_client_guid") in self.ignore_guids:
            return
        source_guid = packet.get("original_client_guid", "")
        pcm = self._decode_voice(source_guid, packet["audio_part1_bytes"])
        if not pcm:
            return
        now = time.monotonic()
        for freq in packet["frequencies"]:
            key = round(freq)
            if key not in self._frequencies:
                continue
            stream = (key, source_guid)
            with self._rx_lock:
                is_new_stream = stream not in self._source_stream_start
                if is_new_stream:
                    self._source_stream_start[stream] = now
                    name = self.clients.get(source_guid, {}).get(
                        "Name", source_guid[:8] or "?")
                    self._source_stream_client[stream] = name
                    self.audio[stream] = []
                    self._packets[stream] = []
                    if key not in self._stream_start:
                        self._stream_start[key] = now
                else:
                    name = self._source_stream_client.get(stream, "?")
                self._source_last_rx[stream] = now
                self.audio[stream].append(pcm)
                self._packets[stream].append(packet["audio_part1_bytes"])
            self._cancel_tx_wait(key)
            if is_new_stream and self.on_transmission_start:
                self.on_transmission_start(key, name)

    def _decode_voice(self, source_guid: str, audio: bytes) -> bytes:
        """Decode one Opus packet with the codec state for its SRS source."""
        decoder_pair = self._decoders.get(source_guid)
        if decoder_pair is None:
            decoder = av.codec.CodecContext.create("libopus", "r")
            # SRS voice is mono. Normalize each source independently so its
            # decoder/resampler state cannot bleed into another transmitter.
            resampler = av.AudioResampler(format="s16", layout="mono", rate=48000)
            decoder_pair = (decoder, resampler)
            self._decoders[source_guid] = decoder_pair
        decoder, resampler = decoder_pair
        try:
            frames = list(decoder.decode(av.Packet(audio)))
        except (av.error.InvalidDataError, StopIteration):
            return b""
        if not frames:
            return b""
        mono = resampler.resample(*frames)
        if not mono:
            return b""
        return b"".join(bytes(frame.planes[0]) for frame in mono)

    def _flush_rx_streams(self, now: float) -> None:
        """Deliver each source's completed stream independently."""
        completed = []
        with self._rx_lock:
            for stream in list(self._source_stream_start):
                if now - self._source_last_rx.get(stream, 0.0) <= 0.4:
                    continue
                freq, _source_guid = stream
                start = self._source_stream_start.pop(stream)
                self._source_last_rx.pop(stream, None)
                name = self._source_stream_client.pop(stream, "?")
                pcm = b"".join(self.audio.pop(stream, []))
                packets = self._packets.pop(stream, [])
                completed.append((freq, name, pcm, now - start, packets))
                if not any(active_freq == freq
                           for active_freq, _guid in self._source_stream_start):
                    self._stream_start.pop(freq, None)
        for freq, name, pcm, duration, packets in completed:
            if self.on_transmission_packets:
                try:
                    self.on_transmission_packets(freq, name, packets, duration)
                except Exception:
                    print(f"[srs] error recording {name}; continuing")
                    traceback.print_exc()
            if self.on_transmission_end:
                try:
                    self.on_transmission_end(freq, name, pcm, duration)
                except Exception:
                    print(f"[srs] error handling completed RX stream from {name}; "
                          "continuing")
                    traceback.print_exc()

    def _watchdog_loop(self) -> None:
        while self._running:
            time.sleep(0.1)
            now = time.monotonic()
            try:
                self._flush_rx_streams(now)
            except Exception:
                print("[srs] error flushing RX streams; watchdog continuing")
                traceback.print_exc()

    def tuned(self) -> dict[str, list[float]]:
        """Everyone else on SRS and the frequencies (MHz) they have set."""
        result = {}
        for guid, client in list(self.clients.items()):
            name = client.get("Name")
            if not name or guid == self.guid or guid in self.ignore_guids:
                continue
            radios = (client.get("RadioInfo") or {}).get("radios")
            if radios is None:
                result[name] = self._tuned.get(guid, [])
                continue
            # Unused radios report a frequency of a few Hz; 2 is the intercom.
            result[name] = self._tuned[guid] = sorted({
                round(radio["freq"] / 1e6, 3) for radio in radios
                if radio.get("freq", 0) > 1e6 and radio.get("modulation") != 2})
        return result

    def seats(self) -> dict[str, tuple[int, int]]:
        """Everyone else on SRS who sits in an aircraft: its unit id and the
        seat (0 is the front). A crew shares the unit id; that is also how SRS
        connects their intercom."""
        result = {}
        for guid, client in list(self.clients.items()):
            name = client.get("Name")
            if not name or guid == self.guid or guid in self.ignore_guids:
                continue
            info = client.get("RadioInfo")
            if info is not None:
                self._units[guid] = info.get("unitId") or 0
            unit = self._units.get(guid, 0)
            if 0 < unit < NOT_AN_AIRCRAFT:
                result[name] = unit, client.get("Seat") or 0
        return result

    def transponders(self) -> dict[str, dict]:
        """The transponder of everyone else on SRS in an aircraft: the mode 3
        `code` as four digits ("" for none) and its `status`.

        SRS reads it in the cockpit, or from its own overlay. It says "off" and
        no code for an aircraft where it can do neither.
        """
        aircraft = self.seats()
        result = {}
        for guid, client in list(self.clients.items()):
            name = client.get("Name")
            if name not in aircraft or guid == self.guid or guid in self.ignore_guids:
                continue
            info = client.get("RadioInfo")
            if info is not None:
                iff = info.get("iff") or {}
                code, status = iff.get("mode3"), iff.get("status")
                self._squawks[guid] = {
                    "code": (f"{code:04d}" if isinstance(code, int)
                             and 0 <= code <= 7777 else ""),
                    "status": {1: "on", 2: "ident"}.get(status, "off")}
            if guid in self._squawks:
                result[name] = self._squawks[guid]
        return result

    def client_position(self, name: str) -> tuple[float, float] | None:
        """Position (lat, lng) of an SRS client by name, or None.

        SRS reports every client's `LatLngPosition` (from the DCS GameGUI
        export), so this is an **independent** way to locate a transmitting
        pilot — useful when the SRS name does not equal the DCS player name.
        """
        if not name:
            return None
        low = name.lower()
        for client in self.clients.values():
            if (client.get("Name") or "").lower() != low:
                continue
            pos = client.get("LatLngPosition") or {}
            lat, lng = pos.get("lat"), pos.get("lng")
            if lat is not None and lng is not None and (lat or lng):
                return float(lat), float(lng)
        return None

    # ---------- transmit ----------

    def transmit(self, pcm_48k: bytes, freq_hz: float,
                 wait_after: float = NORMAL_TX_GAP_SECONDS,
                 emergency: bool = False, label: str = "",
                 to: str = "", on_air=None) -> None:
        """Queue 48 kHz s16 mono PCM for transmission on freq_hz (AM).
        `on_air(packets)` is called when it goes out, if it ever does.
        Encodes to 40 ms opus frames (3840 bytes PCM each, like the SRS
        ExternalAudioClient); the TX thread paces them at 40 ms.
        A fresh encoder per transmission: flushing (encode(None)) closes an
        encoder for good, so a reused one would fail on the second reply."""
        encoder = av.codec.CodecContext.create("libopus", "w")
        encoder.format = "s16"
        encoder.layout = "mono"
        encoder.sample_rate = 48000
        encoder.bit_rate = 32000
        try:
            encoder.options = {"frame_duration": "40"}
            encoder.open()
        except Exception:
            pass  # older PyAV: encoder still accepts our 40 ms frames
        frame_bytes = 1920 * 2  # 1920 samples * 2 bytes = 40 ms @ 48 kHz s16 mono
        pad = (-len(pcm_48k)) % frame_bytes
        if pad:
            pcm_48k += b"\x00" * pad
        packets = []
        for i in range(0, len(pcm_48k), frame_bytes):
            chunk = pcm_48k[i:i + frame_bytes]
            frame = av.AudioFrame.from_ndarray(
                np.frombuffer(chunk, dtype=np.int16).reshape(1, -1),
                format="s16", layout="mono")
            frame.sample_rate = 48000
            packets += [bytes(p) for p in encoder.encode(frame)]
        packets += [bytes(p) for p in encoder.encode(None)]
        queued_at = time.monotonic()
        with self._tx_lock:
            if self._overtaken(label, to, queued_at):
                return
            self._tx_queue.append((freq_hz, packets, max(0.0, wait_after),
                                   emergency))
            self._tx_metadata[id(packets)] = (label, queued_at)
            if on_air:
                self._tx_on_air[id(packets)] = on_air
        self._notify_tx_event("queued", freq_hz, label, 0.0)

    def _overtaken(self, label: str, to: str, now: float) -> bool:
        """ "Go around" goes first on the air. A runway clearance to the same
        pilot that was decided before it must then not be spoken any more: not
        when it is still in the queue, nor when its audio is ready only now
        (True). Call with the lock held."""
        if not to:
            return False
        if _RUNWAY_CLEARANCE.search(label):
            return now - self._clearance_ended.get(to, -1e9) < OVERTAKEN_S
        if _ENDS_CLEARANCE.search(label):
            self._clearance_ended[to] = now
            keep = []
            for item in self._tx_queue:
                queued = self._tx_metadata.get(id(item[1]), ("", 0.0))[0]
                if to in queued and _RUNWAY_CLEARANCE.search(queued):
                    self._tx_metadata.pop(id(item[1]))
                    self._tx_on_air.pop(id(item[1]), None)
                else:
                    keep.append(item)
            self._tx_queue[:] = keep
        return False

    def _notify_tx_event(self, event: str, freq_hz: float, label: str,
                         elapsed: float) -> None:
        callback = self.on_tx_event
        if callback:
            try:
                callback(event, freq_hz, label, elapsed)
            except Exception:
                pass  # diagnostics must never interrupt radio transmission

    def _next_tx_item(self, now: float):
        """Take a transmission only when its channel is free and its wait ends.

        Emergency traffic bypasses the previous ATC wait, but still observes
        listen-before-talk while a pilot is transmitting.
        """
        with self._tx_lock:
            emergency_index = next(
                (i for i, item in enumerate(self._tx_queue) if item[3]), None)
            indices = ([emergency_index] if emergency_index is not None else [])
            indices.extend(i for i in range(len(self._tx_queue))
                           if i != emergency_index)
            for index in indices:
                freq_hz, _packets, _wait_after, emergency = self._tx_queue[index]
                key = round(freq_hz)
                with self._rx_lock:
                    channel_active = key in self._stream_start
                if channel_active:
                    continue
                if not emergency and now < self._tx_not_before.get(key, 0.0):
                    continue
                return self._tx_queue.pop(index)
        return None

    def _record_tx_complete(self, freq_hz: float, wait_after: float,
                            now: float) -> None:
        """Start the requested quiet interval when the audio has finished."""
        with self._tx_lock:
            self._tx_not_before[round(freq_hz)] = now + wait_after

    def _cancel_tx_wait(self, freq_hz: float) -> None:
        """Pilot activity cancels any remaining ATC-to-ATC wait on a channel."""
        with self._tx_lock:
            self._tx_not_before.pop(round(freq_hz), None)

    def _tx_loop(self) -> None:
        """Send queued transmissions paced at 40 ms per 40 ms opus frame."""
        packet_id = 1
        while self._running:
            item = self._next_tx_item(time.monotonic())
            if item is None:
                time.sleep(0.05)
                continue
            freq_hz, packets, wait_after, _emergency = item
            with self._tx_lock:
                label, queued_at = self._tx_metadata.pop(
                    id(packets), ("", time.monotonic()))
                on_air = self._tx_on_air.pop(id(packets), None)
            tx_started = time.monotonic()
            self._notify_tx_event("start", freq_hz, label,
                                  max(0.0, tx_started - queued_at))
            if on_air:
                try:
                    on_air(packets)
                except Exception:
                    print("[srs] error recording a transmission; continuing")
                    traceback.print_exc()
            freq_part = struct.pack("<dBB", float(freq_hz), 0, 0)  # AM, no encryption
            started = tx_started
            for n, opus in enumerate(packets):
                if not self._running:
                    return
                # absolute pacing: packet n goes out at start + n*40 ms
                delay = started + n * 0.040 - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                body = struct.pack("<HHH", 0, len(opus), len(freq_part)) + opus + freq_part
                body += struct.pack("<IQ", self.unit_id, packet_id) + b"\x00"
                body += self.guid.encode() + self.guid.encode()
                try:
                    self._udp.sendto(body, (self.host, self.port))
                except OSError:
                    return
                packet_id += 1
            self._notify_tx_event("end", freq_hz, label,
                                  max(0.0, time.monotonic() - tx_started))
            self._record_tx_complete(freq_hz, wait_after, time.monotonic())

    # ---------- lifecycle ----------

    def start(self) -> None:
        self._running = True
        self._tcp = socket.socket()
        self._tcp.connect((self.host, self.port))
        self._send(MSG_SYNC)
        print(f"[srs] TCP connected to {self.host}:{self.port} as {self.name}")
        threading.Thread(target=self._tcp_loop, daemon=True).start()
        threading.Thread(target=self._udp_loop, daemon=True).start()
        self._tx_thread = threading.Thread(target=self._tx_loop, daemon=True)
        self._tx_thread.start()
        self._watchdog = threading.Thread(target=self._watchdog_loop, daemon=True)
        self._watchdog.start()

    def stop(self) -> None:
        self._running = False
        for sock in (self._tcp, self._udp):
            try:
                if sock:
                    sock.close()
            except OSError:
                pass


def decode_voice_packet(message: bytes) -> dict | None:
    """Decode an SRS UDP voice packet (see UDPVoicePacket.cs)."""
    if len(message) < PACKET_HEADER_LENGTH + FIXED_PACKET_LENGTH + FREQUENCY_SEGMENT_LENGTH:
        return None
    receiving_guid = message[-GUID_LENGTH:].decode(errors="replace")
    original_guid = message[-GUID_LENGTH * 2:-GUID_LENGTH].decode(errors="replace")
    body = message[:-GUID_LENGTH * 2]
    retransmit = body[-1]
    packet_length, audio_length, freq_length = struct.unpack_from("<HHH", body, 0)
    freq_count = freq_length // FREQUENCY_SEGMENT_LENGTH
    audio = body[PACKET_HEADER_LENGTH:PACKET_HEADER_LENGTH + audio_length]
    offset = PACKET_HEADER_LENGTH + audio_length
    frequencies, modulations, encryptions = [], [], []
    for _ in range(freq_count):
        freq = struct.unpack_from("<d", body, offset)[0]
        frequencies.append(freq)
        modulations.append(body[offset + 8])
        encryptions.append(body[offset + 9])
        offset += FREQUENCY_SEGMENT_LENGTH
    unit_id = struct.unpack_from("<I", body, offset)[0]
    packet_number = struct.unpack_from("<Q", body, offset + 4)[0]
    return {
        "guid": receiving_guid,
        "original_client_guid": original_guid,
        "audio_part1_bytes": audio,
        "audio_part1_length": audio_length,
        "frequencies": frequencies,
        "modulations": modulations,
        "encryptions": encryptions,
        "unit_id": unit_id,
        "packet_number": packet_number,
        "retransmit": retransmit,
    }
