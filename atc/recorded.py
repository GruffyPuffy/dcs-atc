"""Real flights from debriefs, flown again by the simulator.

`extract` turns one or more debriefs of the same session into a small file with
the tracks and the calls of the pilots, and no player names. `flight` flies one
of them: along the recorded track, saying the recorded words at the recorded
moments. ATC answers with today's rules, so its answers may differ from the
recording; the pilot does not know that and says what they said then. What was
chance or outside help on the day is given again: the exit, the training tasks,
the answers of the LLM. A heading that is a degree or two off, because the
position of a call is not known exactly, is read back as given now.

    uv run recorded.py debrief/tracks_A.json [tracks_B.json] --name two-for-one
"""

from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path

from brain import Controller
from flights import where

FLIGHTS = Path(__file__).with_name("test_flights")
BEFORE_S = 20  # how long before its first call a flight begins
AFTER_S = 60
STRAIGHT_FT = 60  # how far a left-out point may be off the simplified track


def _points(debrief) -> list[list]:
    """[ts, lat, lon, alt, kt, heading] of the whole flight, in order."""
    points = {p[4]: [p[4], p[0], p[1], p[2], p[5] or 0.0, p[6] or 0.0]
              for track in debrief["tracks"].values() for p in track
              if len(p) >= 7 and p[4]}
    return [points[ts] for ts in sorted(points)]


def _between(a, b, ts) -> list[float]:
    """The point at `ts` on the way from `a` to `b`."""
    share = (ts - a[0]) / (b[0] - a[0]) if b[0] > a[0] else 0.0
    turn = (b[5] - a[5] + 180) % 360 - 180
    return [ts, *(a[i] + (b[i] - a[i]) * share for i in range(1, 5)),
            (a[5] + turn * share) % 360]


def _simplified(points) -> list[list]:
    """Leave out every point that the ones around it already tell."""
    kept, start = points[:1], 0
    for end in range(2, len(points)):
        a, b = points[start], points[end]
        for p in points[start + 1:end]:
            guess = _between(a, b, p[0])
            if (abs(guess[1] - p[1]) * 364_000 > STRAIGHT_FT
                    or abs(guess[2] - p[2]) * 270_000 > STRAIGHT_FT
                    or abs(guess[3] - p[3]) > STRAIGHT_FT
                    or abs(guess[4] - p[4]) > 10
                    or abs((guess[5] - p[5] + 180) % 360 - 180) > 6):
                kept.append(points[end - 1])
                start = end - 1
                break
    return kept + points[-1:]


def extract(debriefs) -> dict:
    """One recorded session as a test flight."""
    pilots, said = [], []
    for debrief in debriefs:
        points = _points(debrief)
        # The log may still hold calls from before this aircraft spawned.
        heard = [c for c in debrief["chatter"]
                 if points and c.get("ts", 0) >= points[0][0]]
        calls = [c for c in heard if c["kind"] == "rx" and c.get("controller")
                 and c["text"] != "<unclear>"]
        said += [c["text"] for c in heard if c["kind"] == "tx"]
        if not calls or not points:
            raise ValueError("no timed track or calls in this debrief")
        first, last = calls[0]["ts"] - BEFORE_S, calls[-1]["ts"] + AFTER_S
        points = [p for p in points if first <= p[0] <= last]
        if not points:
            raise ValueError("no track during the calls")
        pilots.append((debrief["callsign"], points, calls, heard))
    start = min(points[0][0] for _, points, *_ in pilots)

    def spoken(pattern, default):
        found = re.search(pattern, " ".join(said))
        return found[1] if found else default
    wind = re.search(r"[Ww]ind (\d{3}), (\d+) knots", " ".join(said))
    return {
        "date": time.strftime("%Y-%m-%d", time.localtime(start)),
        "runway": spoken(r"runway (\d\d)", "25"),
        "qnh": int(spoken(r"QNH (\d{4})", "2992")) / 100,
        "wind": [int(wind[1]), int(wind[2])] if wind else [0, 0],
        "bullseye": debriefs[0].get("bullseye"),
        "pilots": [{
            "callsign": callsign,
            # What ATC chose at random then, so that the readbacks fit.
            "exit": next((m[1] for c in heard if c["kind"] == "tx"
                          and (m := re.search(r"departure (?:turn \w+ )?Exit "
                                              r"(\w+)", c["text"]))), ""),
            "tasks": [[task["target_lat"], task["target_lon"]] for task in
                      debrief["stingray_training_tasks"].get(callsign, [])
                      if task.get("assigned_at", 0) >= start],
            "headings": [[round(c["ts"] - start, 1), m[1]] for c in heard
                         if c["kind"] == "tx" and (m := re.search(
                             r"heading (\d{3}) to join", c["text"]))],
            "llm": _llm_answers(heard),
            "track": [[round(p[0] - start, 1), round(p[1], 5), round(p[2], 5),
                       *(round(v) for v in p[3:])]
                      for p in _simplified(points)],
            "calls": [[round(c["ts"] - start, 1), c["controller"], c["text"]]
                      for c in calls]}
            for debrief, (callsign, points, calls, heard)
            in zip(debriefs, pilots)]}


def _llm_answers(heard) -> dict:
    """What the LLM chose for which words: {words: [choice, confidence]}."""
    answers, asked = {}, ""
    for c in heard:
        if c["kind"] == "llm_request":
            asked = json.loads(c["text"])["transcript"]
        elif c["kind"] == "llm_response":
            answer = json.loads(c["text"]).get("answer")
            if answer:
                answers[asked] = [answer["candidate_id"], answer["confidence"],
                                  answer["clarification_needed"]]
    return answers


def _as_told_now(text, pilot, recorded, now) -> str:
    """Read back the heading ATC gives now where it was right on the day."""
    then = [heading for ts, heading in recorded["headings"] if ts <= now]
    today = pilot.brain._pilot(pilot.callsign).arrival_join_heading
    if not then or not today or abs(int(then[-1]) - int(today)) > 5:
        return text
    return re.sub(r"\b" + r"[\s,-]*".join(then[-1]) + r"\b", today, text)


def flight(pilot, recorded):
    """Fly and talk as recorded. One `yield` is one tick."""
    track, calls = recorded["track"], list(recorded["calls"])
    begin, at = pilot.sky.clock.now, 0
    while True:
        now = pilot.sky.clock.now - begin
        while at + 1 < len(track) - 1 and track[at + 1][0] <= now:
            at += 1
        a, b = track[at], track[min(at + 1, len(track) - 1)]
        (_, pilot.lat, pilot.lon, pilot.alt, pilot.speed,
         pilot.heading) = _between(a, b, max(a[0], min(b[0], now)))
        while calls and calls[0][0] <= now:
            _, agency, text = calls.pop(0)
            reply = pilot.say(_as_told_now(text, pilot, recorded, now),
                              Controller(agency)) or ""
            # On the day Control gave the heading at once. Now it answers as
            # the SOP says, and waits for the position.
            if (re.fullmatch(r"[\w -]+, Control\.", reply)
                    and pilot.brain._pilot(pilot.callsign).rtb_requested):
                pilot.say(f"{pilot.callsign}, inbound {where(pilot)}",
                          Controller.CONTROL)
        if not calls and now >= track[-1][0]:
            return
        yield


def scenario(path):
    """A scenario for the simulator from a test flight file."""
    data = json.loads(path.read_text())

    def fly(sim):
        sim.set_conditions(data["runway"], data["qnh"], data["wind"],
                           data["bullseye"])
        sim.exits = {p["callsign"]: p["exit"] for p in data["pilots"]}
        sim.targets = [task for p in data["pilots"] for task in p["tasks"]]
        sim.llm_answers = {words: answer for p in data["pilots"]
                           for words, answer in p["llm"].items()}
        flown = []
        for recorded in data["pilots"]:
            _, lat, lon, alt, kt, heading = recorded["track"][0]
            pilot = sim.add(recorded["callsign"], (lat, lon), alt, kt, heading)
            flown.append((pilot, flight(pilot, recorded)))
        return flown
    fly.__name__ = path.stem
    fly.__doc__ = (f"Real flight of {data['date']}, "
                   + ", ".join(p["callsign"] for p in data["pilots"]) + ".")
    return fly


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("debriefs", nargs="+", type=Path)
    parser.add_argument("--name", required=True)
    args = parser.parse_args()
    data = extract([json.loads(path.read_text()) for path in args.debriefs])
    FLIGHTS.mkdir(exist_ok=True)
    path = FLIGHTS / f"{args.name}.json"
    path.write_text(json.dumps(data, separators=(",", ":"))
                    .replace('"pilots"', '\n"pilots"')
                    .replace('"track"', '\n"track"')
                    .replace('"calls"', '\n"calls"')
                    .replace(',[', ',\n[') + "\n")
    print(path)


if __name__ == "__main__":
    main()
