#!/usr/bin/env python3
"""Turn situations from a debrief into regression cases, and run them.

    uv run cases.py scan debrief/tracks_....json          # suspicious calls
    uv run cases.py try  debrief/tracks_....json 16:20:32 --set phase=Takeoff
    uv run cases.py extract debrief/tracks_....json 16:20:32 --name exit-west
    uv run cases.py auto debrief/tracks_....json          # calls ATC made itself
    uv run cases.py session debrief/session_....jsonl     # everyone, in order
    uv run cases.py run [name ...]                        # run saved cases

A case never replays a whole flight. It puts a fresh bot in one situation,
sends one or a few calls, and checks the replies and state. See
`test_cases/README.md` for the file format. The debrief says what the bot
*did*; what it *should* do is written by hand in `expect`.
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import json
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import brain as brain_module
import session_log
from airspace import bearing_distance
from brain import AtcBrain, Controller, Phraseology, PilotState
from ctr import CtrTracker
from monitor import Monitor
from situation import (apply_pilot, check_fields, make_track, make_traffic,
                       pilot_to_dict, restore)
from state_client import Aircraft

CASES_DIR = Path(__file__).with_name("test_cases")
SPEAKER = "Pilot"  # stands in for the real player name in saved cases
_PILOT_KINDS = {"rx", "request", "checkin"}
_ATC_KINDS = {"tx", "handoff"}
_CASE_KEYS = {"name", "why", "source", "known_issue", "situation", "steps"}
_STEP_KEYS = {"say", "also", "agency", "track", "expect", "logged_reply"}
_EXPECT_KEYS = {"reply", "contains", "not_contains", "silent", "understood",
                "state", "unchanged"}
# Per-transmission bookkeeping: always allowed to change under `unchanged`.
_BOOKKEEPING = {
    "last_reply", "last_controller", "checked_in_at", "last_readback",
    "pending_coach", "pending_trainer_info", "last_trainer_state_info",
    "readback_reminder_expected",
}


class CaseError(ValueError):
    """A case file or command that cannot be used as written."""


# ---------- running ----------

@dataclasses.dataclass
class Outcome:
    """What the bot did with one call."""

    said: str
    reply: str | None
    understood: bool
    before: dict
    after: dict

    def changes(self) -> dict[str, tuple]:
        fresh = dataclasses.asdict(PilotState(callsign=""))
        out = {}
        for name in sorted(set(self.before) | set(self.after)):
            old = self.before.get(name, fresh.get(name))
            new = self.after.get(name, fresh.get(name))
            if name == "phase":
                old = getattr(old, "value", old)
                new = getattr(new, "value", new)
            if old != new and name not in _BOOKKEEPING:
                out[name] = (old, new)
        return out


def _fixed_choice(population, *, weights=None, k=1):
    return [population[0]]


def play(situation: dict, steps: list[dict]) -> list[Outcome]:
    """Send the steps, in order, to a fresh brain in `situation`."""
    brain = restore(situation)
    callsign = situation.get("callsign") or ""
    speaker = situation.get("speaker") or SPEAKER
    traffic = make_traffic(situation)
    outcomes = []
    # Random exit choice would make a case pass or fail by luck.
    with mock.patch.object(brain_module.random, "choices", _fixed_choice):
        for step in steps:
            before = pilot_to_dict(brain._pilot(callsign)) if callsign else {}
            track = make_track(brain, callsign,
                               step.get("track", situation.get("track")))
            reply = brain.handle(
                step["say"], track,
                controller=Controller(
                    step.get("agency") or situation["agency"]),
                traffic=traffic, speaker=speaker)
            unparsed = brain.take_unparsed_say_again()
            after = pilot_to_dict(brain._pilot(callsign)) if callsign else {}
            outcomes.append(Outcome(step["say"], reply,
                                    reply is not None and not unparsed,
                                    before, after))
    return outcomes


def check(outcome: Outcome, expect: dict) -> list[str]:
    """Every way the outcome differs from what the step expects."""
    failures = []
    reply = outcome.reply
    low = (reply or "").lower()
    if "reply" in expect and reply != expect["reply"]:
        failures.append(f"reply should be {expect['reply']!r}")
    for text in expect.get("contains", []):
        if text.lower() not in low:
            failures.append(f"reply should contain {text!r}")
    for text in expect.get("not_contains", []):
        if text.lower() in low:
            failures.append(f"reply must not contain {text!r}")
    if "silent" in expect and (reply == "") != expect["silent"]:
        failures.append("reply should be silence" if expect["silent"]
                        else "reply should not be silence")
    if "understood" in expect and outcome.understood != expect["understood"]:
        failures.append("call should be understood" if expect["understood"]
                        else "call should not be understood")
    fresh = dataclasses.asdict(PilotState(callsign=""))
    fresh["phase"] = fresh["phase"].value
    for name, value in (expect.get("state") or {}).items():
        actual = outcome.after.get(name, fresh[name])
        if actual != value:
            failures.append(f"{name} should be {value!r}, is {actual!r}")
    unchanged = expect.get("unchanged")
    if unchanged:
        for name, (old, new) in outcome.changes().items():
            if unchanged is True or name in unchanged:
                failures.append(f"{name} changed: {old!r} -> {new!r}")
    return failures


def validate(case: dict) -> None:
    """Catch typos and unfinished cases, which would otherwise pass silently."""
    def only(where: str, value: dict, allowed: set[str]) -> None:
        extra = sorted(set(value) - allowed)
        if extra:
            raise CaseError(f"{where}: unknown key(s) {', '.join(extra)}")

    only("case", case, _CASE_KEYS)
    if not case.get("situation") or not case.get("steps"):
        raise CaseError("case needs a situation and at least one step")
    for number, step in enumerate(case["steps"], 1):
        where = f"step {number}"
        only(where, step, _STEP_KEYS)
        if not step.get("say"):
            raise CaseError(f"{where}: nothing to say")
        expect = step.get("expect") or {}
        only(f"{where} expect", expect, _EXPECT_KEYS)
        for key in ("contains", "not_contains"):
            if not isinstance(expect.get(key, []), list):
                raise CaseError(f"{where} expect: {key} must be a list")
        names = list(expect.get("state") or {})
        if isinstance(expect.get("unchanged"), list):
            names += expect["unchanged"]
        check_fields(names)
    if not any(step.get("expect") for step in case["steps"]):
        raise CaseError("no step has an `expect`: decide what the bot should do")


def run_case(case: dict) -> list[str]:
    """Run a case with every alternative phrase; return the failures."""
    validate(case)
    steps = case["steps"]
    runs = [steps]
    for index, step in enumerate(steps):
        for phrase in step.get("also", []):
            variant = list(steps)
            variant[index] = {**step, "say": phrase}
            runs.append(variant)
    failures = []
    for run in runs:
        for outcome, step in zip(play(case["situation"], run), run):
            for problem in check(outcome, step.get("expect") or {}):
                line = f"{outcome.said!r} -> {outcome.reply!r}: {problem}"
                if line not in failures:
                    failures.append(line)
    return failures


def case_files() -> list[Path]:
    return sorted(CASES_DIR.glob("*.json"))


# ---------- reading debriefs ----------

@dataclasses.dataclass
class Call:
    """One pilot transmission found in a debrief."""

    index: int
    t: str
    ts: float
    agency: str
    text: str
    logged: list[str]  # what the bot answered at the time
    situation: dict
    exact: bool  # True when the bot recorded the situation itself
    speech: dict | None = None  # how well it was heard


def _agency(event: dict) -> str:
    agency = str(event.get("controller") or "").lower()
    return agency if agency in {c.value for c in Controller} else ""


class _Inferred:
    """Reconstructs pilot state from what ATC said, for older debriefs.

    Only facts the transcript shows are set. Failure counters and radar
    latches are invisible here, so they stay at defaults.
    """

    # Instructions the bot expects read back (see READBACK_REMINDER_KEYS).
    _WANTS_READBACK = re.compile(
        r"after departure|cleared taxi|line up and wait|cleared for|"
        r"cleared to land|\bfly heading|\bturn (?:left|right) heading|"
        r"\bclimb to|\bdescend to|\bvacate (?:left|right)")

    def __init__(self) -> None:
        self.state: dict = {}
        self.runway = ""
        self.wind = ""
        self.qnh = ""
        self.weather = ""
        self._was_pending = False

    def _drop(self, *names: str) -> None:
        for name in names:
            self.state.pop(name, None)

    def pilot_spoke(self, agency: str) -> None:
        if self.state.get("pending_handoff_to") == agency:
            self._drop("pending_handoff_to")
        self.state["last_controller"] = self.state["checked_in_at"] = agency
        # Taken as answered, unless ATC's reply says otherwise.
        self._was_pending = bool(self.state.pop("readback_pending", False))

    def atc_spoke(self, text: str, agency: str, meta: bool) -> None:
        state, low = self.state, text.lower()
        arrival = ("break_cleared", "cleared_landing", "descend_issued",
                   "go_around_circuit", "landing_runway", "landing_rollout_seen",
                   "landing_exit_instruction_announced", "landing_exit_side")
        runway = re.search(r"\brunway (\d{2})\b", low)
        if runway and "negative" not in low:
            self.runway = runway.group(1)
        wind = re.search(r"\bwind (calm|\d{3}, \d+ knots)", low)
        if wind:
            self.wind = wind.group(1)
        qnh = re.search(r"\bqnh (\d{4})", low)
        if qnh and "negative" not in low:
            self.qnh = qnh.group(1)
        if low.endswith("stand by"):
            return
        if self._was_pending and meta:
            state["readback_pending"] = True
        if meta:
            return
        self._was_pending = False
        if self._WANTS_READBACK.search(low):
            state["readback_pending"] = True
        state["last_reply"] = text
        if "state reset" in low:
            keep = {k: state[k] for k in
                    ("last_reply", "last_controller", "checked_in_at")
                    if k in state}
            self.state = keep
            return
        if "clearance cancelled" in low:
            self._drop("last_clearance", *arrival)
        if "after departure" in low:
            state["last_clearance"] = text
            gate = re.search(r"\bexit (\w+)", low)
            if gate:
                state["exit_gate"] = gate.group(1).title()
        if "cleared taxi" in low:
            state["last_clearance"] = text
        if "cleared for takeoff" in low:
            self._drop("climb_issued", "control_checkin_received",
                       "departure_climb_angels", "arrival_join_issued",
                       "arrival_join_readback_complete", "cleared_inbound",
                       "stingray_radar_contact_confirmed", *arrival)
        # Ground's opening information, which the pilot must read back.
        if agency == "ground" and "in use, qnh" in low:
            state.update(info_issued=True, ground_checkin_seen=True)
            weather = re.search(r"weather is (.+?)\. ", text)
            if weather:
                self.weather = weather.group(1)
                state.update(ground_information_complete=True,
                             ground_info_readback_required=True)
        if "advise when ready for clearance" in low or "after departure" in low:
            self._drop("info_issued", "ground_info_readback_required")
        climb = re.search(r"\bclimb to angels (\d+)", low)
        if climb:
            state.update(climb_issued=True, control_checkin_received=True,
                         departure_climb_angels=int(climb.group(1)))
        if agency == "stingray":
            if "radar contact" in low and "negative" not in low:
                state["stingray_radar_contact_confirmed"] = True
            if "rtb" in low and "copy" in low:
                state["rtb_requested"] = True
        join = re.search(r"\bjoin via entry (\w+)", low)
        if join:
            self._drop("rtb_requested")
            state.update(entry_gate=f"Entry {join.group(1).title()}",
                         arrival_join_issued=True, cleared_inbound=True)
            heading = re.search(r"\bheading (\d{3})\b", low)
            if heading:
                state["arrival_join_heading"] = heading.group(1)
        if re.search(r"\bdescend\b", low):
            state.update(descend_issued=True,
                         arrival_join_readback_complete=True)
        if "overhead break" in low and "cleared" in low:
            state.update(break_cleared=True, last_clearance=text)
        if "cleared to land" in low and "already" not in low:
            state.update(cleared_landing=True, last_clearance=text,
                         landing_runway=self.runway)
        if "go around" in low or "rejoin" in low:
            self._drop("cleared_landing", "landing_runway")
            state.update(go_around_circuit=True, last_clearance=text)
        vacate = re.search(r"\bvacate (left|right)\b", low)
        if vacate:
            state.update(landing_exit_instruction_announced=True,
                         landing_rollout_seen=True, last_clearance=text,
                         landing_exit_side=vacate.group(1))
        contact = re.search(
            r"\bcontact (?:\w+ )?(ground|tower|control|stingray)\b", low)
        if contact:
            state["pending_handoff_to"] = contact.group(1)


def _track_at(samples: list, ts: float) -> dict | None:
    """The last radar sample at or before `ts` (positions, not the future)."""
    best = None
    for point in samples:
        if len(point) < 7 or point[4] is None or point[4] > ts:
            continue
        best = point
    if best is None or ts - best[4] > 15:
        return None
    return {"lat": best[0], "lon": best[1], "alt_ft": best[2],
            "heading": best[6] or 0.0, "speed_kt": best[5] or 0.0}


def _date_events(events: list[dict], path: Path) -> list[dict]:
    """Events with a `ts`, for debriefs from before it was recorded.

    Those only have the clock time `t`. The date is in the file name.
    """
    if all(e.get("ts") is not None for e in events):
        return events
    match = re.search(r"_(\d{8})-\d{6}", path.name)
    day = datetime.strptime(match.group(1) if match else "20000101", "%Y%m%d")
    day = day.replace(tzinfo=timezone.utc).timestamp()
    dated, last = [], 0.0
    for event in events:
        if event.get("ts") is None and event.get("t"):
            h, m, s = (int(part) for part in event["t"].split(":"))
            ts = day + h * 3600 + m * 60 + s
            if ts < last - 12 * 3600:  # past midnight
                day += 86400
                ts += 86400
            event = {**event, "ts": ts}
        if event.get("ts") is not None:
            last = event["ts"]
            dated.append(event)
    return dated


def _date_samples(samples: list, events: list[dict]) -> list:
    """Track samples with time, speed and heading, for the same debriefs.

    They only have positions, but each event stores where the aircraft was, so
    the events tell when it passed a sample. The rest is interpolated.
    """
    anchors, start = [], 0
    for event in events:
        if event.get("lat") is None or start >= len(samples):
            continue
        index = min(range(start, len(samples)), key=lambda i: (
            abs(samples[i][0] - event["lat"]) + abs(samples[i][1] - event["lon"])))
        if bearing_distance(*samples[index][:2], event["lat"],
                            event["lon"])[1] < 0.3:
            anchors.append((index, event["ts"]))
            start = index
    dated, heading = [], 0.0
    for (first, begin), (last, end) in zip(anchors, anchors[1:]):
        if last <= first:
            continue
        step = (end - begin) / (last - first)
        for index in range(first, last + 1):
            lat, lon, alt = samples[index][:3]
            before = samples[max(0, index - 2)]
            bearing, moved = bearing_distance(before[0], before[1], lat, lon)
            speed = moved / (min(index, 2) * step) * 3600 if index and step else 0
            if moved > 0.005:
                heading = bearing
            dated.append([lat, lon, alt, "", begin + (index - first) * step,
                          min(speed, 700.0), heading])
    return dated


def load_calls(path: Path) -> list[Call]:
    """Every pilot call in a debrief, each with the situation it was made in."""
    data = json.loads(path.read_text(encoding="utf-8"))
    callsign = data.get("callsign") or ""
    if not callsign:
        named = [cs for cs in data.get("comms") or {} if re.search(r"\d", cs)]
        callsign = named[0] if len(named) == 1 else ""
    if not callsign:
        raise CaseError(f"{path.name}: no callsign recorded in this debrief")
    match = re.match(r"tracks_([^_]+)_", path.name)
    field = (data.get("airfield")
             or (match.group(1) if match else "kutaisi")).title()
    player = data.get("player") or ""
    comms = data.get("comms") or {}
    # Calls made before the bot knew the callsign are stored under the player.
    keys = list(dict.fromkeys((player, callsign)))
    events = sorted((e for key in keys
                     for e in _date_events(comms.get(key, []), path)),
                    key=lambda e: e["ts"])
    points = [p for key in keys for p in (data.get("tracks") or {}).get(key, [])]
    if any(len(p) > 4 for p in points):
        samples = sorted((p for p in points if len(p) > 4 and p[4] is not None),
                         key=lambda p: p[4])
    else:
        samples = _date_samples(points, events)
    recorded = list(data.get("situations") or [])
    meta = AtcBrain(phraseology=Phraseology.load())._is_meta_reply
    inferred, phase, calls = _Inferred(), "Idle", []
    speech = {e.get("ts"): e["speech"] for e in data.get("chatter") or []
              if e.get("speech")}
    for index, event in enumerate(events):
        kind, text, agency = event["kind"], event["text"], _agency(event)
        if kind == "state":
            phase = text if text != "Unknown" else phase
        elif kind in _ATC_KINDS:
            inferred.atc_spoke(text, agency, meta(text))
        elif text.startswith("<"):
            continue  # "<unclear>": speech recognition gave the bot nothing
        elif kind in _PILOT_KINDS and agency:
            logged = []
            for later in events[index + 1:]:
                if later["kind"] in _PILOT_KINDS or later["ts"] - event["ts"] > 30:
                    break
                if later["kind"] in _ATC_KINDS:
                    logged.append(later["text"])
            exact = next((s for s in recorded if s.get("text") == text
                          and s.get("agency") == agency
                          and abs(s.get("ts", 0) - event["ts"]) < 60), None)
            if exact is not None:
                recorded.remove(exact)
                situation = {k: v for k, v in exact.items()
                             if k not in ("ts", "t", "text", "schema")}
                situation["callsign"] = situation.get("callsign") or callsign
            else:
                pilot = {**inferred.state, "phase": phase}
                situation = {
                    "airfield": field, "callsign": callsign,
                    "agency": agency, "bullseye": data.get("bullseye"),
                    "pilots": {callsign: pilot},
                    "track": _track_at(samples, event["ts"]),
                }
                for name in ("runway", "wind", "qnh", "weather"):
                    if getattr(inferred, name):
                        situation[name] = getattr(inferred, name)
            calls.append(Call(index, event.get("t") or "", event["ts"], agency,
                              text, logged, situation, exact is not None,
                              speech.get(event["ts"])))
            inferred.pilot_spoke(agency)
    return calls


def find_call(calls: list[Call], where: str) -> Call:
    """A call by its log time (16:20:32) or its scan number (#54)."""
    if where.startswith("#"):
        found = [c for c in calls if str(c.index) == where[1:]]
    else:
        found = [c for c in calls if c.t == where]
    if len(found) == 1:
        return found[0]
    if found:
        raise CaseError(f"{where} matches several calls; use one of: "
                        + ", ".join(f"#{c.index}" for c in found))
    raise CaseError(f"no pilot call at {where}; run `scan --all` to list them")


def parse_set(pairs: list[str]) -> dict:
    """`phase=Takeoff break_cleared=true` -> typed state values."""
    out = {}
    for pair in pairs:
        name, sep, raw = pair.partition("=")
        if not sep:
            raise CaseError(f"--set needs field=value, got {pair!r}")
        try:
            out[name] = json.loads(raw)
        except ValueError:
            out[name] = raw
    check_fields(out)
    return out


def with_state(situation: dict, values: dict) -> dict:
    situation = copy.deepcopy(situation)
    pilot = situation.setdefault("pilots", {}).setdefault(
        situation["callsign"], {})
    pilot.update(values)
    apply_pilot(PilotState(callsign=""), pilot)  # rejects a bad phase early
    return situation


def anonymise(situation: dict) -> dict:
    """Replace player names, so a committed case names no real person."""
    situation = copy.deepcopy(situation)
    names = {situation.get("speaker") or SPEAKER: SPEAKER}
    for unit in situation.get("traffic") or []:
        player = unit.get("player") or ""
        if player:
            unit["player"] = names.setdefault(player, f"Other {len(names)}")
    situation["speaker"] = SPEAKER
    # A raw speaker name can also be a pilot key before check-in.
    situation["pilots"] = {names.get(cs, cs): values for cs, values
                           in (situation.get("pilots") or {}).items()}
    situation["active_pilots"] = [
        names.get(cs, cs) for cs in situation.get("active_pilots") or []]
    if not situation["active_pilots"]:
        del situation["active_pilots"]
    return situation


# ---------- calls ATC made by itself ----------

def replay_automatic(entry: dict) -> list[str]:
    """What the radar monitor says now in a recorded situation."""
    brain = restore(entry)
    callsign, player = entry["callsign"], entry["speaker"]
    track = entry["track"]
    me = Aircraft(callsign=entry.get("unit") or callsign, player=player,
                  type="", lat=track["lat"], lon=track["lon"],
                  alt_ft=track["alt_ft"], heading=track["heading"],
                  coalition=2, category=0, speed_kt=track["speed_kt"])
    units = [u for u in make_traffic(entry) if u.player != player] + [me]
    # Everyone's state is already restored: nobody joins or leaves here.
    brain.sync_speakers = brain.set_active_pilots = lambda *_args: None
    said: list[str] = []
    tracker = CtrTracker(brain.airfield)
    if entry.get("was_inside") is not None:
        tracker._inside[callsign] = entry["was_inside"]
    monitor = Monitor(
        brain=brain, lock=threading.RLock(),
        state=SimpleNamespace(aircraft=lambda: [me], all_units=lambda: units),
        airfield=brain.airfield, tracker=tracker, log=lambda _line: None,
        speak=lambda text, **_kw: said.append(text),
        speak_to_pilot=lambda _cs, text, *_args: said.append(text),
        freq_for=lambda role: role,
        working_controller=brain.working_controller, play_wav=None,
        trainer_info_to_player=lambda *_args: None,
        radio_setup_lines=lambda: [])
    monitor.seen_players.add(player)
    monitor.seen_units[player] = me.callsign
    monitor.greeted.add(player)
    monitor.tick()
    return said


def cmd_auto(args) -> int:
    data = json.loads(args.debrief.read_text(encoding="utf-8"))
    entries = data.get("automatic")
    if entries is None:
        print("this debrief is from before automatic calls were recorded")
        return 0
    print(f"{args.debrief.name}: {len(entries)} automatic calls, "
          f"bot {data.get('bot')}")
    changed = 0
    for entry in entries:
        now = replay_automatic(entry)
        same = entry["reply"] in now
        changed += not same
        track, pilot = entry["track"], entry["pilots"].get(entry["callsign"], {})
        print(f"\n{entry['t']}  {pilot.get('phase', 'Idle')}  "
              f"{track['alt_ft']:.0f} ft  {track['speed_kt']:.0f} kt"
              + ("" if same else "  [different now]"))
        print(f"  logged: {entry['reply']}")
        if not same:
            print(f"  now:    {' | '.join(now) or '<silent>'}")
    print(f"\n{changed} different now")
    return 0


# ---------- commands ----------

def _show(value: str | None) -> str:
    return {None: "<no reply>", "": "<silent>"}.get(value, value)


def _concern(call: Call, outcome: Outcome, previous: Call | None) -> str:
    """Why this call deserves a look, or "" if nothing stands out."""
    logged = " ".join(call.logged).lower()
    if "say again" in logged or "stand by" in logged:
        return "still not understood" if not outcome.understood \
            else "was not understood, is now"
    if "cancelled" in logged:
        return "clearance was cancelled"
    if "negative" in logged:
        return "pilot was corrected"
    if (previous and call.logged and call.logged == previous.logged):
        return "same answer twice"
    if not outcome.understood:
        # The bot coped at the time. With inferred state that usually means
        # the log lacks something, not that the bot got worse.
        return ("no longer understood" if call.exact
                else "no longer understood, or inferred state is incomplete")
    return ""


def cmd_scan(args) -> int:
    calls = load_calls(args.debrief)
    exact = sum(c.exact for c in calls)
    print(f"{args.debrief.name}: {len(calls)} pilot calls, "
          f"{exact} with recorded state, {len(calls) - exact} inferred")
    if not calls:
        print("nothing to replay: this debrief has no pilot calls")
    shown, previous = 0, None
    for call in calls:
        outcome = play(call.situation, [{"say": call.text}])[0]
        concern = _concern(call, outcome, previous)
        previous = call
        if not concern and not args.all:
            continue
        shown += 1
        pilot = call.situation["pilots"].get(call.situation["callsign"], {})
        print(f"\n#{call.index}  {call.t}  {call.agency}  "
              f"{pilot.get('phase', 'Idle')}"
              + (f"  [{concern}]" if concern else ""))
        print(f"  pilot:  {call.text}")
        if call.speech:
            heard = call.speech
            print(f"  heard:  {heard['seconds']} s, peak "
                  f"{heard['peak_dbfs']} dBFS, confidence "
                  + (f"{heard['confidence']}%" if heard["confidence"]
                     is not None else "unknown"))
        print(f"  logged: {' | '.join(call.logged) or '<silent>'}")
        print(f"  now:    {_show(outcome.reply)}")
    print(f"\n{shown} shown" + ("" if args.all else "; --all lists every call"))
    return 0


LONG_WAIT_S = 5.0  # an ATC call held this long before it got on the air


def session_lines(events: list[dict]) -> list[tuple[str, str]]:
    """(line, why it deserves a look or "") for every event of a session."""
    heard = [e for e in events if e["event"] == "heard"]
    sent = [e for e in events if e["event"] == "sent"]
    lines = []
    for event in events:
        kind, look = event["event"], ""
        if kind == "heard":
            over = sorted({other["who"] for other in heard
                           if other is not event
                           and other["freq"] == event["freq"]
                           and other["ts"] < event["ts"] + event["seconds"]
                           and event["ts"] < other["ts"] + other["seconds"]})
            if event["dropped"]:
                look = f"not used: {event['dropped']}"
            elif over:
                look = f"talked over {', '.join(over)}"
            else:
                continue  # its words follow as a radio event
            text = f"{event['freq']:.3f}  {event['who']}: {event['seconds']} s"
        elif kind == "sent":
            continue  # shown with the call it belongs to
        elif kind == "radio":
            who = "ATC" if event["kind"] == "tx" else event["who"]
            if event["kind"] == "rx" and event["callsign"]:
                who += f" ({event['callsign']})"
            text = (f"{event['freq']:.3f}  {event['controller']}  "
                    f"{who}: {event['text']}")
            if event["kind"] not in ("rx", "tx"):
                text = f"[{event['kind']}] {who}: {event['text']}"
            elif event["kind"] == "rx" and not event["callsign"]:
                look = "callsign not known"
            elif event["kind"] == "tx" and event["controller"] != "atis":
                on_air = next((s for s in sent if s["freq"] == event["freq"]
                               and s["ts"] > event["ts"] - 2
                               and s["text"]
                               and event["text"].endswith(s["text"])), None)
                if on_air is None:
                    look = "never went on the air"
                else:
                    sent.remove(on_air)
                    if on_air["waited"] >= LONG_WAIT_S:
                        look = f"waited {on_air['waited']} s"
        else:
            text = kind.upper() + "  " + ", ".join(
                f"{key}={value}" for key, value in event.items()
                if key not in ("ts", "t", "event"))
            if kind == "problem":
                look = "bot error"
            elif kind == "state":
                look = "; ".join(
                    f"{key[len('speaker '):]} matches no aircraft"
                    for key, value in event.items()
                    if key.startswith("speaker ") and value == "no aircraft")
                if event.get("bridge") == "down":
                    look = "no contact with DCS"
        lines.append((f"{event['t']}  {text}", look))
    return lines


def cmd_session(args) -> int:
    lines = session_lines(session_log.read(args.session))
    looks = 0
    for line, look in lines:
        looks += bool(look)
        if look or not args.short:
            print(line + (f"   << {look}" if look else ""))
    print(f"\n{len(lines)} events, {looks} to look at (<<)")
    return 0


def cmd_try(args) -> int:
    call = find_call(load_calls(args.debrief), args.at)
    situation = with_state(call.situation, parse_set(args.set))
    print(f"{call.t} {call.agency}, state "
          + ("recorded by the bot" if call.exact else
             "INFERRED from the transcript") + ":")
    print(json.dumps(situation["pilots"], indent=2))
    print(f"logged: {' | '.join(call.logged) or '<silent>'}")
    for phrase in args.say or [call.text]:
        outcome = play(situation, [{"say": phrase}])[0]
        print(f"\npilot: {phrase}\nbot:   {_show(outcome.reply)}"
              + ("" if outcome.understood else "   (not understood)"))
        for name, (old, new) in outcome.changes().items():
            print(f"       {name}: {old!r} -> {new!r}")
    return 0


def cmd_extract(args) -> int:
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", args.name):
        raise CaseError("--name must be lowercase words joined by dashes")
    path = CASES_DIR / f"{args.name}.json"
    if path.exists() and not args.force:
        raise CaseError(f"{path.name} exists; --force replaces it")
    call = find_call(load_calls(args.debrief), args.at)
    changed = parse_set(args.set)
    # The file name holds the player name; callsign and time identify it.
    stamp = re.search(r"(\d{8}-\d{6}(?:-\d+)?)$", args.debrief.stem)
    source = {"sortie": f"{call.situation['callsign']} "
                        f"{stamp.group(1) if stamp else ''}".strip(),
              "at": call.t,
              "state": "recorded" if call.exact else "inferred"}
    if changed:
        source["corrected"] = changed
    case = {
        "name": args.name,
        "why": args.why or "",
        "source": source,
        "situation": anonymise(with_state(call.situation, changed)),
        "steps": [{"say": call.text, "logged_reply": call.logged,
                   "expect": {}}],
    }
    CASES_DIR.mkdir(exist_ok=True)
    path.write_text(json.dumps(case, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    print(f"wrote {path}\nNow fill in `why` and `expect`; the case fails "
          "until it says what the bot should do.")
    return 0


def load_case(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise CaseError(f"{path.name}: {error}") from error


def cmd_run(args) -> int:
    paths = case_files()
    if args.names:
        known = {p.stem: p for p in paths}
        missing = [n for n in args.names if n not in known]
        if missing:
            raise CaseError(f"no such case: {', '.join(missing)}")
        paths = [known[n] for n in args.names]
    bad = 0
    for path in paths:
        try:
            case = load_case(path)
            failures = run_case(case)
        except (ValueError, KeyError, TypeError) as error:
            case, failures = {}, [f"broken case: {error}"]
        if case.get("known_issue"):
            if failures:
                print(f"KNOWN  {path.stem}: {case['known_issue']}")
                continue
            failures = ["passes now: remove `known_issue`"]
        print(f"{'FAIL ' if failures else 'ok   '}  {path.stem}")
        for line in failures:
            print(f"         {line}")
        bad += bool(failures)
    print(f"\n{len(paths)} cases, {bad} failing")
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="list suspicious calls in a debrief")
    scan.add_argument("debrief", type=Path)
    scan.add_argument("--all", action="store_true", help="list every call")
    scan.set_defaults(func=cmd_scan)

    def add_situation(command):
        command.add_argument("debrief", type=Path)
        command.add_argument("at", help="log time (16:20:32) or number (#54)")
        command.add_argument("--set", nargs="+", default=[], metavar="F=V",
                             help="correct the state, e.g. phase=Takeoff")

    auto = sub.add_parser("auto", help="replay the calls ATC made by itself")
    auto.add_argument("debrief", type=Path)
    auto.set_defaults(func=cmd_auto)

    session = sub.add_parser("session",
                             help="show what happened to everyone, in order")
    session.add_argument("session", type=Path)
    session.add_argument("--short", action="store_true",
                         help="only the events that deserve a look")
    session.set_defaults(func=cmd_session)

    attempt = sub.add_parser("try", help="replay one situation, save nothing")
    add_situation(attempt)
    attempt.add_argument("--say", action="append",
                         help="phrase to send instead (repeatable)")
    attempt.set_defaults(func=cmd_try)

    extract = sub.add_parser("extract", help="save a situation as a case")
    add_situation(extract)
    extract.add_argument("--name", required=True)
    extract.add_argument("--why", help="what went wrong in the flight")
    extract.add_argument("--force", action="store_true")
    extract.set_defaults(func=cmd_extract)

    run = sub.add_parser("run", help="run saved cases")
    run.add_argument("names", nargs="*")
    run.set_defaults(func=cmd_run)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
