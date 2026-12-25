"""How late would every ATC call be on the air, if talking took time?

In a simulation everybody talks in no time. Here the same calls go through the
bot's real transmit queue (`SrsClient`): one voice at a time on each channel,
ATC listens before it speaks, pilots wait until the channel is free, and ATC
leaves its quiet gaps for readbacks.
"""

from __future__ import annotations

from dataclasses import dataclass

from srs_client import SrsClient

WORDS_PER_S = 2.7
THINKING_S = 1.5  # from the end of a call to the queue: speech to text to speech
STEP_S = 0.1
CHANNEL_HZ = 251_000_000


@dataclass
class Call:
    """One transmission; `pilot` is empty for a call by ATC."""

    at: float
    agency: str
    text: str
    pilot: str = ""
    to: str = ""  # the callsign that ATC calls
    answer: bool = False  # to the pilot's call before it
    emergency: bool = False
    gap: float = 0.0  # the quiet time ATC leaves behind it
    started: float = 0.0

    @property
    def seconds(self) -> float:
        return len(self.text.split()) / WORDS_PER_S

    @property
    def late(self) -> float:
        return self.started - self.at


def on_the_air(calls: list[Call]) -> list[Call]:
    """The same calls, with the moment each one was heard."""
    done: list[Call] = []
    for agency in dict.fromkeys(call.agency for call in calls):
        done += _one_channel([c for c in calls if c.agency == agency])
    return sorted(done, key=lambda call: call.started)


def _one_channel(calls: list[Call]) -> list[Call]:
    radio = SrsClient("nowhere", 0, "test", [CHANNEL_HZ])
    todo = [call for call in calls if not call.answer]
    answers: dict[int, list[Call]] = {}  # by the call they belong to
    for call in calls:
        if call.answer:
            answers.setdefault(id(asked), []).append(call)
        elif call.pilot:
            asked = call
    waiting: list[Call] = []  # pilots who listen until the channel is free
    done: list[Call] = []
    talking: Call | None = None
    now = 0.0
    while todo or waiting or radio._tx_queue or talking:
        if not (waiting or radio._tx_queue or talking):
            now = max(now, min(call.at for call in todo))
        for call in [c for c in todo if c.at <= now]:
            todo.remove(call)
            if call.pilot:
                waiting.append(call)
            elif not radio._overtaken(call.text, call.to, now):
                radio._tx_queue.append((CHANNEL_HZ, call, call.gap,
                                        call.emergency))
                radio._tx_metadata[id(call)] = call.text, now
        if talking and now >= talking.started + talking.seconds:
            if talking.pilot:
                radio._stream_start.pop(CHANNEL_HZ)
                for answer in answers.get(id(talking), []):
                    answer.at = now + THINKING_S
                    todo.append(answer)
            else:
                radio._record_tx_complete(CHANNEL_HZ, talking.gap, now)
            talking = None
        if talking is None:
            item = radio._next_tx_item(now)
            if item:
                talking = item[1]
            elif waiting:
                talking = waiting.pop(0)
                radio._cancel_tx_wait(CHANNEL_HZ)
                radio._stream_start[CHANNEL_HZ] = now
            if talking:
                talking.started = now
                done.append(talking)
        now += STEP_S
    return done
