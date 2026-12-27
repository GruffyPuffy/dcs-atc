"""The radar monitor: every call ATC makes without being asked.

`atc_bot` calls `Monitor.tick()` every `TICK_S` seconds. One tick reads the live
positions once and, for each player, runs the brain's checks in a fixed order
and speaks what they return. The order matters: checks change the pilot's state,
so an earlier one can arm or silence a later one in the same tick.

Everything the tick touches is handed in, so the tests fly it with a fake state
client and a recording `speak` (see tests/test_monitor.py).
"""

from __future__ import annotations

import time

import topgun
from airspace import bearing_distance
from brain import (Controller, RADIO_ANSWER_POLICY, RADIO_EMERGENCY_POLICY,
                   RADIO_NORMAL_POLICY)
from situation import capture as capture_situation
from state_client import slot_callsign
from voice_recorder import OFF_TEXT, ON_TEXT

TICK_S = 2.0
# How long Control waits for a check-in after Tower's handoff.
CHECKIN_WAIT_S = 10.0
# Tower's exit instruction waits until the aircraft is on the ground and slow
# enough to be a landing rollout, so a touch-and-go is not mistaken for landing.
# 80 kt gives margin above the DCS airspeed gauge floor (~58 kt) while staying
# well below a touch-and-go speed (~120+ kt).
LANDING_ROLLOUT_MAX_KT = 80.0
# ...and low enough to actually be on the ground. `runway_occupied` accepts
# anything below 500 ft AGL, so without this a low, slow aircraft could receive
# the runway-exit instruction while still airborne.
LANDING_ROLLOUT_MAX_AGL_FT = 50.0


def is_landing_rollout(on_runway: bool, speed_kt: float,
                       agl_ft: float = 0.0) -> bool:
    """True if the aircraft is on the runway and slow enough to be a rollout.

    Used to trigger Tower's runway-exit instruction: a touch-and-go is still
    fast, so it stays in the landing flow instead of being sent to Ground.
    """
    return (bool(on_runway) and speed_kt <= LANDING_ROLLOUT_MAX_KT
            and agl_ft <= LANDING_ROLLOUT_MAX_AGL_FT)


class Monitor:
    """Watches live positions: warns on unannounced CTR entry, issues
    go-arounds when the runway is occupied on final, and gives every clearance
    and handoff that radar triggers."""

    def __init__(self, *, brain, lock, state, airfield, tracker, log, speak,
                 speak_to_pilot, freq_for, working_controller, play_wav,
                 trainer_info_to_player, radio_setup_lines, map_service=None,
                 topgun_on=False, topgun_bust_clip=None,
                 tower_position=lambda: None, recorder=None):
        self.brain = brain
        self.lock = lock
        self.state = state  # None when the DCS bridge is disabled
        self.airfield = airfield
        self.tracker = tracker
        self.log = log
        self.speak = self._noting(speak, 0)
        self.speak_to_pilot = self._noting(speak_to_pilot, 1)
        # What the checks of the current player looked at, for the debrief.
        self._seen: dict | None = None
        self.freq_for = freq_for
        self.working_controller = working_controller
        self.play_wav = play_wav
        self.trainer_info_to_player = trainer_info_to_player
        self.radio_setup_lines = radio_setup_lines
        self.map_service = map_service
        self.topgun_on = topgun_on
        self.topgun_bust_clip = topgun_bust_clip
        self.tower_position = tower_position
        # TopGun's per-callsign bust timer (close + low + fast held for
        # BUST_HOLD_S).
        self._bust_watch = topgun.BustWatch()
        self._sent_to_control: dict[str, float] = {}  # callsign -> when
        self.greeted: set[str] = set()  # players already sent the radio setup
        self.recorder = recorder  # voice_recorder.py; None: there is none
        self.told_rec: set[str] = set()  # players who know that REC is on
        self.seen_players: set[str] = set()
        self.seen_units: dict[str, str] = {}

    def _noting(self, speak, text_at: int):
        """`speak`, that also saves why the call was made (for the debrief).

        `text_at` is the position of the spoken text in its arguments.
        """
        def noted(*args, **kwargs):
            seen = self._seen
            speak(*args, **kwargs)
            if seen is not None:
                self.map_service.record_automatic(
                    {**seen, "reply": args[text_at]})
        return noted

    def _look(self, ac, callsign: str, all_units) -> None:
        """Remember the situation before the checks; never disturb them."""
        self._seen = None
        if self.map_service is None:
            return
        try:
            self._seen = {
                **capture_situation(
                    self.brain, ac.player, "",
                    self.brain.working_controller(callsign),
                    self.tracker.track(callsign, ac.lat, ac.lon, ac.alt_ft,
                                       ac.heading,
                                       getattr(ac, "speed_kt", 0.0)),
                    all_units),
                "callsign": callsign, "unit": ac.callsign,
                "was_inside": self.tracker.is_inside(callsign)}
        except Exception as error:  # noqa: BLE001 - a debrief aid only
            self.log(f"situation snapshot failed for {callsign!r}: {error}")

    def _players_by_squawk(self) -> tuple[list, list[tuple]]:
        """The players, with the callsign of their squawk if that counts, and
        what to tell those who got another one, once everything knows it."""
        names = getattr(self.state, "names", None)
        if names is None:
            return self.state.aircraft(), []
        units = self.state.aircraft(slots=True)
        with self.lock:
            notices = names.update(units, self.brain, time.monotonic())
            calls = [self.brain.callsign_by_squawk(notice) for notice in notices]
        return names.renamed(units), list(zip(notices, calls))

    def _tell_callsign(self, notice, call: str) -> None:
        self.log(f"SQUAWK {notice.code or '-'}: {notice.player}  {notice.kind}  "
                 f"{notice.old or '-'} -> {notice.new}")
        if self.map_service is not None:
            self.map_service.session_note(
                "callsign", player=notice.player, what=notice.kind,
                squawk=notice.code, old=notice.old, new=notice.new)
        try:
            self.state.message(notice.text(), player=notice.player,
                               duration=20.0, mission=True)
        except (OSError, RuntimeError):
            pass  # the bridge is down; the debug page shows it too
        if call:
            name = notice.new if notice.kind == "new" else notice.old
            with self.lock:
                pilot = self.brain._pilot(name)
                pilot.last_reply = call
                pilot.last_controller = Controller.GROUND.value
            self.speak(call, freq=self.freq_for(Controller.GROUND),
                       controller=Controller.GROUND, callsign=name)

    def _tell_recording(self, online: set[str]) -> None:
        """Tell who does not know it yet that REC was turned on, or off."""
        if self.recorder is None:
            return
        on = self.recorder.on
        for player in sorted(online):
            if (player in self.told_rec) == on:
                continue
            try:
                sent = self.state.message(ON_TEXT if on else OFF_TEXT, player=player,
                                          duration=30.0, mission=True)
            except (OSError, RuntimeError):
                return  # bridge down; retry next tick
            if sent:
                (self.told_rec.add if on else self.told_rec.discard)(player)
                self.log(f"REC {'on' if on else 'off'}: told {player}")

    def tick(self) -> None:
        """Run every check once, for every player."""
        self._seen = None
        with self.lock:
            due_reminders = self.brain.pop_due_readback_reminders()
            reminders = [(callsign, self.brain.readback_reminder(callsign))
                         for callsign in due_reminders]
        for callsign, reminder in reminders:
            self.log(f"READBACK REMINDER: {callsign}")
            self.speak_to_pilot(callsign, reminder)
            # For a join readback, the one-shot reminder is the final
            # timeout: queue its "no further readback needed" notice
            # before releasing the radar descent backstop. This preserves
            # radio order and prevents the flight from getting stuck.
            with self.lock:
                released = self.brain.complete_join_readback_timeout(callsign)
            if released:
                self.log(f"JOIN READBACK TIMEOUT: {callsign}; continue arrival")
        if self.state is None:
            return
        try:
            players, renamed = self._players_by_squawk()
            all_units = self.state.all_units()
            online = {ac.player for ac in players if ac.player}
            with self.lock:
                for name in self.seen_players - online:
                    self.brain.forget_readback(
                        self.brain.callsign_for_speaker(name))
                # Keep the callsign registry and speaker map in step with
                # who is actually flying: learn dynamic-slot callsigns, prune
                # departed players, and seed "player -> callsign" for the
                # units whose name *is* a callsign (DCS reports only the
                # name, so a synthetic one is deliberately not seeded).
                self.brain.sync_speakers(
                    [(ac.player, ac.callsign) for ac in players])
                # Solo training mode: with one (or zero) players online, an
                # unrecognized call is prompted instead of ignored.
                self.brain.set_pilot_count(len(players))
                # Known callsigns online, used to attribute a garbled call to
                # a pilot whose flight name the transmission still resembles.
                # Only pilots we can actually name are included: a raw unit
                # name ("Kutaisi_F/A-18C Lot 20_2-") could only mislead it.
                self.brain.set_active_pilots(
                    self.brain.known_callsigns([ac.player for ac in players]))
                self.brain.note_formations([ac for ac in players if ac.player])
            for name in list(self.seen_players - online):
                self.log(f"PLAYER LEFT: {name}")
                self.seen_players.discard(name)
                self.seen_units.pop(name, None)
                self.greeted.discard(name)
                self.told_rec.discard(name)
                if self.map_service is not None:
                    self.map_service.end_spawn(name)
            for ac in players:
                if not ac.player:
                    continue
                prev_unit = self.seen_units.get(ac.player)
                respawned = (prev_unit is not None
                             and prev_unit != ac.callsign)
                if ac.player in self.seen_players and not respawned:
                    continue
                seeded = slot_callsign(ac.callsign) or "-"
                with self.lock:
                    known = self.brain.callsign_for_speaker(ac.player)
                callsign = "" if known == ac.player else known
                spawn_callsign = callsign or slot_callsign(ac.callsign)
                spawn_ramp = None
                if (self.airfield is not None
                        and ac.alt_ft - self.airfield.elevation_ft <= 50.0
                        and ac.speed_kt <= LANDING_ROLLOUT_MAX_KT):
                    spawn_ramp = self.airfield.nearest_parking_area(
                        ac.lat, ac.lon, max_distance_nm=0.75)
                if spawn_callsign:
                    with self.lock:
                        # This branch runs only for a newly detected join
                        # or respawn. A callsign can outlive its DCS player
                        # session, so every new spawn starts with a wholly
                        # fresh phase and task state.
                        self.brain.reset_pilot_state(spawn_callsign)
                        # Else a pilot who was last seen outside the zone and
                        # respawns on the ramp is warned for entering it.
                        self.tracker.forget(spawn_callsign)
                        self.brain.set_spawn_ramp(spawn_callsign, spawn_ramp)
                if respawned:
                    self.log(f"PLAYER RESPAWN: {ac.player}  "
                             f"{prev_unit!r} -> {ac.callsign!r}  "
                             f"slot={seeded}  known={callsign or '-'}")
                    if self.map_service is not None:
                        self.map_service.end_spawn(ac.player)
                else:
                    self.seen_players.add(ac.player)
                    self.log(f"PLAYER JOIN: {ac.player}  type={ac.type}  "
                             f"unit={ac.callsign!r}  slot={seeded}  "
                             f"known={callsign or '-'}")
                self.seen_units[ac.player] = ac.callsign
                if self.map_service is not None:
                    self.map_service.begin_spawn(
                        ac.player, callsign, unit=ac.callsign)
            for notice, call in renamed:
                self._tell_callsign(notice, call)
            # Greet each newly-seen pilot with the radio setup, so they can
            # tune in without reading the docs. Use the targeted mission
            # message path; it never falls back to a mission-wide broadcast.
            # Retry until the bridge confirms delivery.
            for ac in players:
                if ac.player and ac.player not in self.greeted:
                    try:
                        if self.state.message("\n".join(self.radio_setup_lines()),
                                              player=ac.player, duration=20.0,
                                              mission=True):
                            self.greeted.add(ac.player)
                    except (OSError, RuntimeError):
                        pass  # bridge down; retry next tick
            self._tell_recording(online)
            # Record the debrief trail whether or not the map page is open,
            # so a completed sortie is saved even with no browser polling.
            if self.map_service is not None:
                self.map_service.record(players)
            for ac in players:
                # Address the pilot by their flight callsign (learned from
                # their transmissions), not the raw DCS unit name.
                with self.lock:
                    callsign = self.brain.callsign_for_speaker(ac.player)
                    self._look(ac, callsign, all_units)
                    event, tr = self.tracker.update(callsign, ac.lat, ac.lon,
                                                    ac.alt_ft, ac.heading,
                                                    getattr(ac, "speed_kt", 0.0))
                    warning = self.brain.on_ctr_event(callsign, event, tr)
                if warning:
                    self.log(f"CTR {event.value}: {callsign} ({ac.player})")
                    self.speak_to_pilot(callsign, warning,
                                        *RADIO_EMERGENCY_POLICY)
                # TopGun easter egg: only for a pilot who asked to bust the
                # tower, and only once per pass. This is off to the side of
                # the ATC state machine: it plays a sting and adds nothing to
                # the clearance log.
                if self.topgun_on:
                    with self.lock:
                        armed = self.brain.topgun_armed(callsign)
                    if armed:
                        pos = self.tower_position()
                        if pos is not None:
                            _, tdist = bearing_distance(
                                ac.lat, ac.lon, pos[0], pos[1])
                            agl = ac.alt_ft - self.airfield.elevation_ft
                            spd = getattr(ac, "speed_kt", 0.0)
                            # The 2 s poll can skip a 200 m cylinder at
                            # 500 kt; observe() tests the segment from the
                            # last sample, interpolated at closest approach.
                            if tdist <= topgun.BUST_DEBUG_NM:
                                self.log(f"TOPGUN: {callsign} "
                                         f"{tdist * 1852:.0f}m "
                                         f"{agl:.0f}ft AGL {spd:.0f}kt")
                            if self._bust_watch.observe(
                                    callsign, ac.lat, ac.lon, agl, spd,
                                    pos[0], pos[1], time.monotonic()):
                                with self.lock:
                                    self.brain.disarm_topgun(callsign)
                                self.log(f"TOPGUN: tower busted by {callsign} "
                                         f"({ac.player}) at {tdist:.2f} nm, "
                                         f"{agl:.0f} ft AGL, {spd:.0f} kt")
                                ctrl = self.working_controller(callsign)
                                pin = f"{callsign}, {topgun.BUST_LINE}"
                                if self.topgun_bust_clip is not None:
                                    self.play_wav(self.topgun_bust_clip,
                                                  self.freq_for(ctrl),
                                                  controller=ctrl, text=pin)
                                else:
                                    self.speak(pin, freq=self.freq_for(ctrl),
                                               controller=ctrl,
                                               callsign=callsign)
                on_final = self.airfield.is_on_final(ac.lat, ac.lon, ac.heading)
                if on_final:
                    with self.lock:
                        occupied = self.brain.landing_too_late(
                            callsign, tr, all_units, ac.player)
                        call = self.brain.check_final(callsign, on_final,
                                                      occupied, all_units)
                    if call:
                        self.log(f"RUNWAY OCCUPIED: {callsign} ({ac.player})")
                        self.speak_to_pilot(callsign, call,
                                            *RADIO_EMERGENCY_POLICY)
                else:
                    with self.lock:
                        self.brain.check_final(callsign, False, False)
                # Radar-driven landing clearance: once the arrival has
                # rolled out of the pattern turn and is established on
                # final, Tower clears them to land unprompted (the OHB
                # and pattern calls are status, not a request).
                with self.lock:
                    land_call = self.brain.check_landing_clearance(
                        callsign, tr, all_units, speaker=ac.player)
                if land_call:
                    self.log(f"CLEARED TO LAND (radar): {callsign} "
                             f"({ac.player})")
                    self.speak_to_pilot(callsign, land_call,
                                        *RADIO_ANSWER_POLICY)
                # Broke off without a word: tell them where to go.
                with self.lock:
                    rejoin = self.brain.check_flew_away(callsign)
                if rejoin:
                    self.log(f"FLEW AWAY: {callsign} ({ac.player})")
                    self.speak_to_pilot(callsign, rejoin, *RADIO_ANSWER_POLICY)
                # Altitude bust: above the CTR ceiling while still under
                # Tower/Ground control (not handed to Control).
                with self.lock:
                    alt_call = self.brain.check_altitude(callsign, tr)
                if alt_call:
                    self.log(f"ALTITUDE BUST: {callsign} ({ac.player})")
                    self.speak_to_pilot(callsign, alt_call,
                                        *RADIO_EMERGENCY_POLICY)
                # Runway incursion: on the runway without a clearance. Only on
                # the ground: a low go-around cannot "vacate".
                on_rwy = self.airfield.runway_occupied(
                    [ac], exclude=None, on_runway=True, max_alt_ft_agl=50.0)
                with self.lock:
                    inc_call = self.brain.check_incursion(callsign, on_rwy)
                if inc_call:
                    self.log(f"RUNWAY INCURSION: {callsign} ({ac.player})")
                    self.speak_to_pilot(callsign, inc_call,
                                        *RADIO_EMERGENCY_POLICY)
                # Call back a pilot held for an occupied runway, unprompted,
                # once it clears (takeoff line-up or landing clearance).
                with self.lock:
                    busy = self.brain.runway_taken(callsign, tr, all_units,
                                                   ac.player)
                    clear_call = self.brain.check_runway_clear(callsign, busy)
                if clear_call:
                    self.log(f"RUNWAY CLEAR: {callsign} ({ac.player})")
                    self.speak(clear_call, controller=Controller.TOWER,
                               callsign=callsign,
                               radio_policy=RADIO_ANSWER_POLICY[0],
                               radio_wait=RADIO_ANSWER_POLICY[1])
                on_rwy_self = self.airfield.runway_occupied(
                    [ac], exclude=None, on_runway=True)
                landed = is_landing_rollout(
                    on_rwy_self, getattr(ac, "speed_kt", 0.0),
                    ac.alt_ft - self.airfield.elevation_ft)
                with self.lock:
                    landing_call = self.brain.check_landing_handoff(
                        callsign, on_rwy_self, rollout=landed)
                if landing_call:
                    if "contact Ground" in landing_call:
                        self.log(f"RUNWAY VACATED: {callsign} "
                                 f"({ac.player}) -> Ground")
                    else:
                        self.log(f"LANDING EXIT: {callsign} ({ac.player})")
                    self.speak(landing_call, controller=Controller.TOWER,
                               callsign=callsign,
                               radio_policy=RADIO_ANSWER_POLICY[0],
                               radio_wait=RADIO_ANSWER_POLICY[1])
                # Tower hands the flight to Control at its outbound exit arc.
                with self.lock:
                    dep_handoff = self.brain.check_departure_handoff(callsign, tr)
                if dep_handoff:
                    self._sent_to_control[callsign] = time.monotonic()
                    self.log(f"AIRBORNE: {callsign} ({ac.player}) -> Control")
                    self.speak(dep_handoff, controller=Controller.TOWER,
                               callsign=callsign,
                               radio_policy=RADIO_ANSWER_POLICY[0],
                               radio_wait=RADIO_ANSWER_POLICY[1])
                # Control issues the climb after a check-in, or as a
                # conservative radar fallback at/beyond the departure exit.
                # Not right behind Tower's handoff: they get time to check in.
                climb = None
                if (time.monotonic() - self._sent_to_control.get(callsign, -99)
                        >= CHECKIN_WAIT_S):
                    with self.lock:
                        climb = self.brain.check_departure_climb(callsign, tr)
                if climb:
                    self.log(f"CLIMB: {callsign} ({ac.player})")
                    self.speak(climb, freq=self.freq_for(Controller.CONTROL),
                               controller=Controller.CONTROL, callsign=callsign,
                               radio_policy=RADIO_ANSWER_POLICY[0],
                               radio_wait=RADIO_ANSWER_POLICY[1])
                # Stingray handoff: once the departure reaches its stored
                # Angels target, Control pushes them to AWACS on channel 3.
                # We do not simulate Stingray, but the call still goes out.
                with self.lock:
                    stingray = self.brain.check_stingray_handoff(callsign, tr)
                if stingray:
                    self.log(f"STINGRAY: {callsign} ({ac.player})")
                    self.speak(stingray, freq=self.freq_for(Controller.CONTROL),
                               controller=Controller.CONTROL, callsign=callsign,
                               radio_policy=RADIO_ANSWER_POLICY[0],
                               radio_wait=RADIO_ANSWER_POLICY[1])
                # Optional Stingray training task: monitor the assigned
                # Bullseye cylinder independently for each player.
                with self.lock:
                    training_complete = self.brain.check_stingray_training_task(
                        callsign, tr)
                if training_complete:
                    self.log(f"STINGRAY TASK COMPLETE: {callsign} ({ac.player})")
                    self.speak(training_complete,
                               freq=self.freq_for(Controller.STINGRAY),
                               controller=Controller.STINGRAY, callsign=callsign,
                               radio_policy=RADIO_NORMAL_POLICY[0],
                               radio_wait=RADIO_NORMAL_POLICY[1])
                # An enemy group that comes close is called out once.
                with self.lock:
                    threat = self.brain.check_threat(callsign, tr, all_units,
                                                     ac.player)
                if threat:
                    self.log(f"THREAT: {callsign} ({ac.player})")
                    self.speak(threat, freq=self.freq_for(Controller.STINGRAY),
                               controller=Controller.STINGRAY, callsign=callsign,
                               radio_policy=RADIO_ANSWER_POLICY[0],
                               radio_wait=RADIO_ANSWER_POLICY[1])
                # After an RTB call, AWACS makes one distance-based push
                # back to Control. A pilot who misses it can still check in
                # directly on Control; no repeated push is needed.
                with self.lock:
                    rtb_handoff = self.brain.check_stingray_rtb_handoff(
                        callsign, tr)
                if rtb_handoff:
                    self.log(f"RTB HANDOFF: {callsign} ({ac.player}) -> Control")
                    self.speak(rtb_handoff, freq=self.freq_for(Controller.STINGRAY),
                               controller=Controller.STINGRAY, callsign=callsign,
                               radio_policy=RADIO_ANSWER_POLICY[0],
                               radio_wait=RADIO_ANSWER_POLICY[1])
                # Give Control's 15 NM descent backstop priority over a
                # same-tick spatial handoff. If it issues the clearance,
                # let that call go out first; the handoff monitor can
                # transfer the flight on the next track update.
                with self.lock:
                    descend = self.brain.check_arrival_descent(callsign, tr)
                if descend:
                    self.log(f"DESCEND: {callsign} ({ac.player})")
                    self.speak(descend, freq=self.freq_for(Controller.CONTROL),
                               controller=Controller.CONTROL, callsign=callsign,
                               radio_policy=RADIO_ANSWER_POLICY[0],
                               radio_wait=RADIO_ANSWER_POLICY[1])
                else:
                    # Control transfers in the active entry's lead-in
                    # zone. Entry arc and CTR remain late fallbacks; a
                    # missed descent readback never blocks this handoff.
                    with self.lock:
                        tower_handoff = self.brain.check_arrival_tower_handoff(
                            callsign, tr)
                    if tower_handoff:
                        self.log(f"ARRIVAL HANDOFF: {callsign} "
                                 f"({ac.player}) -> Tower")
                        self.speak(tower_handoff,
                                   freq=self.freq_for(Controller.CONTROL),
                                   controller=Controller.CONTROL,
                                   callsign=callsign,
                                   radio_policy=RADIO_ANSWER_POLICY[0],
                                   radio_wait=RADIO_ANSWER_POLICY[1])
                # Takeoff clearance: after the pilot reads back "line up and
                # wait", wait until they are actually lined up on the runway
                # before clearing takeoff (they may still be taxiing on).
                with self.lock:
                    lineup = self.brain.check_lineup(callsign, tr,
                                                     all_units, ac.player)
                if lineup:
                    self.log(f"LINED UP: {callsign} ({ac.player})")
                    self.speak(lineup, controller=Controller.TOWER,
                               callsign=callsign,
                               radio_policy=RADIO_ANSWER_POLICY[0],
                               radio_wait=RADIO_ANSWER_POLICY[1])
                # Last, and only if nothing else was said to this pilot: what
                # they do that was not cleared (deviations.py).
                with self.lock:
                    deviation = self.brain.check_deviation(callsign, tr)
                    policy = self.brain.take_radio_policy()
                if deviation:
                    self.log(f"DEVIATION: {callsign} ({ac.player})")
                    self.speak_to_pilot(callsign, deviation, *policy)
                # Radar checks above can change state without a radio call.
                # Emit the pilot's private state trace after all this tick's
                # checks, with deduplication performed by the brain.
                with self.lock:
                    changed_info = self.brain.take_changed_trainer_info(callsign)
                if changed_info:
                    self.trainer_info_to_player(ac.player, changed_info)
        except (OSError, RuntimeError):
            # Bridge down or mission not running; retry next tick.
            if self.map_service is not None:
                self.map_service.session_state(bridge="down")
