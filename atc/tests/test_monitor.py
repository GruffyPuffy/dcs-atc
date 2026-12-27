"""The radar monitor, one 2-second tick at a time.

`Monitor.tick` decides which unprompted calls go out, in what order, and on
which frequency. The first tests pin that wiring with scripted checks; the rest
fly whole flights through the real brain (see sky.py) and compare every
unprompted call, word for word.
"""

from types import SimpleNamespace

import pytest

import topgun
from brain import (Phase, RADIO_ANSWER_POLICY, RADIO_EMERGENCY_POLICY,
                   RADIO_NORMAL_POLICY)
from flights import (C, G, S, T, call, circuit, come_home, from_north, land,
                     leave, line_up, pattern, silent_flight, take_off,
                     taxi_out, vacate, whole_flight, words)
from sky import Sky


# ---- the wiring: which checks run, in what order, on which frequency ----

# Emergencies go out on the frequency the pilot is on (here Ground), the rest
# on the frequency of the controller who gives the call.
CHECKS = [
    ("on_ctr_event", G, RADIO_EMERGENCY_POLICY),
    ("check_final", G, RADIO_EMERGENCY_POLICY),
    ("check_landing_clearance", G, RADIO_ANSWER_POLICY),
    ("check_flew_away", G, RADIO_ANSWER_POLICY),
    ("check_altitude", G, RADIO_EMERGENCY_POLICY),
    ("check_incursion", G, RADIO_EMERGENCY_POLICY),
    ("check_runway_clear", T, RADIO_ANSWER_POLICY),
    ("check_landing_handoff", T, RADIO_ANSWER_POLICY),
    ("check_departure_handoff", T, RADIO_ANSWER_POLICY),
    ("check_departure_climb", C, RADIO_ANSWER_POLICY),
    ("check_stingray_handoff", C, RADIO_ANSWER_POLICY),
    ("check_stingray_training_task", S, RADIO_NORMAL_POLICY),
    ("check_threat", S, RADIO_ANSWER_POLICY),
    ("check_stingray_rtb_handoff", S, RADIO_ANSWER_POLICY),
    ("check_arrival_descent", C, RADIO_ANSWER_POLICY),
    ("check_arrival_tower_handoff", C, RADIO_ANSWER_POLICY),
    ("check_lineup", T, RADIO_ANSWER_POLICY),
    ("check_deviation", G, RADIO_NORMAL_POLICY),
]
NAMES = [name for name, _, _ in CHECKS]
# With the two that say nothing on the radio by themselves.
ORDER = [NAMES[0], "topgun_armed", *NAMES[1:], "take_changed_trainer_info"]


def scripted(airfield, monkeypatch, says=()):
    """A pilot on final whose checks answer their own name if in `says`."""
    sky = Sky(airfield, monkeypatch)
    pilot = sky.pilots[0]
    pilot.on_final("25", 3.0).set_alt(1000)
    sky.tick()  # joined
    sky.brain._pilot(pilot.callsign).last_controller = "ground"
    sky.monitor.topgun_on = True
    ran = []

    def script(name):
        def check(callsign, *args, **kwargs):
            ran.append((name, args, kwargs))
            return name if name in says else None
        monkeypatch.setattr(sky.brain, name, check)
    for name in ORDER:
        script(name)
    return sky, ran


def test_every_check_runs_once_and_in_this_order(airfield, monkeypatch):
    sky, ran = scripted(airfield, monkeypatch)
    sky.tick()
    assert [name for name, _, _ in ran] == ORDER
    assert not sky.heard and not sky.private


def test_no_check_is_left_out_of_the_list(airfield, monkeypatch):
    """A new `check_*` must be wired in here, or named as not a radar call."""
    brain = Sky(airfield, monkeypatch).brain
    compatibility = {"check_descent_handoff"}
    assert {name for name in dir(brain) if name.startswith("check_")} == \
        set(NAMES) - {"on_ctr_event"} | compatibility


@pytest.mark.parametrize("silent", ["check_arrival_descent",
                                    "check_arrival_tower_handoff"])
def test_each_call_goes_out_once_on_its_own_frequency(airfield, monkeypatch,
                                                      silent):
    """All at once; only the descent holds back the handoff to Tower, and the
    handoff to Control the climb."""
    held = {silent, "check_departure_climb"}
    sky, _ = scripted(airfield, monkeypatch, set(NAMES) - {silent})
    sky.tick()
    assert [(h.text, h.agency, (h.policy, h.wait)) for h in sky.heard] == \
        [check for check in CHECKS if check[0] not in held]
    assert {h.callsign for h in sky.heard} == {"Colt 1-1"}


def test_the_climb_waits_for_a_check_in_after_the_handoff(airfield,
                                                          monkeypatch):
    sky, ran = scripted(airfield, monkeypatch, {"check_departure_climb"})
    sky.monitor._sent_to_control["Colt 1-1"] = sky.clock.now
    for _ in range(5):
        sky.tick()
        assert len(sky.heard) == (sky.clock.now
                                  - sky.monitor._sent_to_control["Colt 1-1"]
                                  >= 10)


def test_a_descent_goes_before_the_handoff_to_tower(airfield, monkeypatch):
    sky, ran = scripted(airfield, monkeypatch, {
        "check_arrival_descent", "check_arrival_tower_handoff"})
    sky.tick()
    assert [h.text for h in sky.heard] == ["check_arrival_descent"]
    assert "check_arrival_tower_handoff" not in [name for name, _, _ in ran]


def test_off_final_the_go_around_is_rearmed_and_not_spoken(airfield,
                                                           monkeypatch):
    sky, ran = scripted(airfield, monkeypatch, {"check_final"})
    sky.pilots[0].park("Ramp South")
    sky.tick()
    assert [args for name, args, _ in ran if name == "check_final"] == \
        [(False, False)]
    assert not sky.heard


def told(ran):
    """What each runway check was told, with traffic as unit names."""
    def plain(value):
        return ([unit.callsign for unit in value] if isinstance(value, list)
                else value)
    return {name: ([plain(arg) for arg in args if type(arg) in
                    (bool, list, str)], {k: plain(v) for k, v in
                                         kwargs.items()})
            for name, args, kwargs in ran}


def test_ai_on_the_runway_counts_as_traffic_for_a_pilot_on_final(
        airfield, monkeypatch):
    sky, ran = scripted(airfield, monkeypatch)
    sky.pilots[0].on_final("25", 0.9)  # at 3 miles there is still time
    truck = sky.pilots[0].unit()
    truck.callsign, truck.player, truck.speed_kt = "Truck", "", 0
    truck.lat, truck.lon = sky.pilots[0].runway(0.6)
    truck.alt_ft = sky.airfield.elevation_ft
    sky.state.ai = [truck]
    sky.tick()
    knows, both = told(ran), ["Colt11", "Truck"]
    assert knows["check_final"] == ([True, True, both], {})
    assert knows["check_landing_clearance"] == ([both], {"speaker": "Pilot"})
    assert knows["check_incursion"] == ([False], {})
    assert knows["check_runway_clear"] == ([True], {})
    assert knows["check_landing_handoff"] == ([False], {"rollout": False})
    assert knows["check_lineup"] == ([both, "Pilot"], {})


@pytest.mark.parametrize("speed,height,rollout", [
    (60, 0, True), (140, 0, False), (60, 300, False)])
def test_a_pilot_on_the_runway_does_not_block_themselves(
        airfield, monkeypatch, speed, height, rollout):
    sky, ran = scripted(airfield, monkeypatch)
    pilot = sky.pilots[0]
    pilot.lat, pilot.lon = pilot.runway(0.6)
    pilot.speed, pilot.alt = speed, sky.airfield.elevation_ft + height
    sky.tick()
    knows = told(ran)
    assert knows["check_incursion"] == ([height == 0], {})
    assert knows["check_runway_clear"] == ([False], {})
    assert knows["check_landing_handoff"] == ([True], {"rollout": rollout})


def test_the_state_trace_goes_to_its_own_pilot(airfield, monkeypatch):
    sky, _ = scripted(airfield, monkeypatch, {"take_changed_trainer_info"})
    sky.tick()
    assert sky.private == [("Pilot", "take_changed_trainer_info")]


# ---- whole flights ----

TAKEOFF = (T, "Colt 1-1, Tower, fly runway heading, cleared for takeoff "
              "runway 25.")
TO_CONTROL = (T, "Colt 1-1, Tower, contact Control on channel 8.")
CLIMB = (C, "Colt 1-1, Control, radar contact, climb to Angels 12.")
TO_STINGRAY = (C, "Colt 1-1, Control, contact Stingray on channel 3.")
FROM_STINGRAY = (S, "Colt 1-1, Stingray, contact Kutaisi Control on channel 8.")
NO_READBACK = (C, "Colt 1-1, Control, no further readback needed.")
DOWN_5000 = (C, "Colt 1-1, Control, descend and maintain 5000 feet.")
DOWN_1500 = (C, "Colt 1-1, Control, descend to 1500 feet.")
TO_TOWER = (C, "Colt 1-1, Control, contact Tower on channel 7.")
LAND = (T, "Colt 1-1, Tower, wind calm, runway 25, cleared to land.")
VACATE = (T, "Colt 1-1, Tower, vacate left.")


def reminder(agency):
    return agency, "Colt 1-1, read back the clearance."


def assert_heard(p, script):
    assert p.heard() == [(agency, words(p, text)) for agency, text in script]


def assert_never_two_at_once(sky):
    """One call per pilot per tick, but for the end of a join readback."""
    ticks = {}
    for h in sky.heard:
        if h.tick is not None:
            ticks.setdefault((h.callsign, h.tick), []).append(h.text)
    crowded = [texts for texts in ticks.values() if len(texts) > 1]
    assert all("no further readback needed" in texts[0] and
               "descend and maintain" in texts[1] and len(texts) == 2
               for texts in crowded), crowded


@pytest.mark.parametrize("runway", ["25", "07"])
def test_a_whole_flight(airfield, monkeypatch, runway):
    sky = Sky(airfield, monkeypatch, runway)
    colt, = sky.pilots
    sky.run(whole_flight(colt))
    assert_heard(colt, [TAKEOFF, TO_CONTROL, TO_STINGRAY, FROM_STINGRAY,
                        DOWN_1500, TO_TOWER, LAND, VACATE])
    assert_never_two_at_once(sky)
    assert colt.phase() == Phase.TAXI


@pytest.mark.parametrize("runway", ["25", "07"])
def test_radar_covers_for_a_pilot_who_misses_the_calls(airfield, monkeypatch,
                                                       runway):
    """Climb and both descents come by themselves, each reminded once."""
    sky = Sky(airfield, monkeypatch, runway)
    colt, = sky.pilots
    sky.run(silent_flight(colt))
    assert_heard(colt, [
        TAKEOFF, reminder(T), TO_CONTROL,
        # Never checked in with Control, so the reminder is on Tower.
        CLIMB, reminder(T), TO_STINGRAY,
        NO_READBACK, DOWN_5000, reminder(C), DOWN_1500, reminder(C), TO_TOWER,
        LAND, VACATE])
    assert_never_two_at_once(sky)


def test_a_climb_waits_until_the_flight_has_left_the_zone(airfield,
                                                          monkeypatch):
    """Checked in too early: no climb yet, and then without asking again."""
    sky = Sky(airfield, monkeypatch)
    colt, = sky.pilots

    def early(p):
        yield from taxi_out(p)
        call(p, "Tower, Colt 1, at runway 25, ready for departure", T)
        yield from line_up(p)
        yield from take_off(p)
        call(p, "Control, Colt 1, at 1500 ft", C)
        assert not p.climb()
        yield from leave(p, talks=False)
    sky.run(early(colt))
    climbs = [h for h in sky.heard if "climb to Angels" in h.text]
    assert len(climbs) == 1 and climbs[0].tick is not None
    assert climbs[0].agency == C
    assert_never_two_at_once(sky)


# ---- over the mountains ----

@pytest.mark.parametrize("talks", [True, False])
@pytest.mark.parametrize("runway", ["25", "07"])
def test_an_arrival_over_the_northern_mountains(airfield, monkeypatch, runway,
                                                talks):
    sky = Sky(airfield, monkeypatch, runway)
    colt, = sky.pilots
    sky.run(from_north(colt, talks))
    assert colt.closest >= 500
    assert_never_two_at_once(sky)

    def down(feet):
        return (C, f"Colt 1-1, Control, descend and maintain {feet} feet due "
                   "to terrain.")
    last = DOWN_1500 if runway == "07" else (
        C, "Colt 1-1, Control, descend to 1500 feet when clear of high "
           "terrain.")
    again = reminder(C)
    if talks:  # the first step, to 12000, answered the readback
        script = [down(9000), down(6000), last, TO_TOWER]
    else:
        script = [NO_READBACK, down(11000), again, down(8000), again,
                  DOWN_5000, again, last]
        # On 25 the handoff comes before that last reminder is due.
        script += [TO_TOWER] if runway == "25" else [again, TO_TOWER]
    assert colt.heard() == script


# ---- two aircraft ----

def as_ford(script):
    return [(agency, text.replace("Colt 1", "Ford 2"))
            for agency, text in script]


@pytest.mark.parametrize("runway", ["25", "07"])
def test_two_whole_flights_two_minutes_apart(airfield, monkeypatch, runway):
    """Each hears its own calls and nothing of the other's."""
    sky = Sky(airfield, monkeypatch, runway, ("Colt 1", "Ford 2"))
    colt, ford = sky.pilots

    def later(p):
        yield from p.wait(60)
        yield from whole_flight(p)
    sky.run(whole_flight(colt), later(ford))
    script = [TAKEOFF, TO_CONTROL, TO_STINGRAY, FROM_STINGRAY, DOWN_1500,
              TO_TOWER, LAND, VACATE]
    assert_heard(colt, script)
    assert_heard(ford, as_ford(script))
    assert_never_two_at_once(sky)


@pytest.mark.parametrize("runway", ["25", "07"])
def test_the_second_waits_until_the_first_has_left_the_runway(
        airfield, monkeypatch, runway):
    sky = Sky(airfield, monkeypatch, runway, ("Colt 1", "Ford 2"))
    colt, ford = sky.pilots

    def first(p):
        yield from taxi_out(p)
        call(p, "Tower, Colt 1, at runway 25, ready for departure", T)
        yield from line_up(p)
        call(p, "Runway heading, cleared for takeoff runway 25, Colt 1", T)
        yield from p.until(lambda: ford.told("hold short, runway"), 200)
        yield from p.wait(30)
        assert ford.heard() == []
        yield from take_off(p, reads_back=False)

    def second(p):
        yield from taxi_out(p)
        yield from p.until(lambda: colt.phase() == Phase.TAKEOFF)
        call(p, "Tower, Colt 1, at runway 25, ready for departure", T)
        yield from p.until(lambda: p.heard(), 200)
        # Not a moment sooner than Colt was off the runway.
        assert not p.airfield.runway_occupied([colt.unit()])
        yield from line_up(p)
        yield from take_off(p)
    sky.run(first(colt), second(ford))
    assert_heard(colt, [TAKEOFF])
    assert_heard(ford, as_ford([
        (T, "Colt 1-1, Tower, line up and wait runway 25."), TAKEOFF]))


@pytest.mark.parametrize("runway", ["25", "07"])
def test_go_around_and_warning_when_someone_blocks_the_runway(
        airfield, monkeypatch, runway):
    """Ford strays onto the runway while Colt is on final."""
    sky = Sky(airfield, monkeypatch, runway, ("Colt 1", "Ford 2"))
    colt, ford = sky.pilots
    ford.brain.remember_speaker("Ford 2", "Ford 2-1")

    def arrive(p):
        yield
        p.lat, p.lon = p.from_field(90 if runway == "25" else 270, 30)
        p.alt = 12000
        yield
        yield from come_home(p)
        ford.lat, ford.lon = ford.runway(0.6)
        yield from pattern(p)
        yield from p.go(p.runway(0), 140, 700,
                        until=lambda: p.told("go around"))
        yield from p.go(p.runway(0), 160, 1500)  # still on final: not again
        ford.park("Ramp South")
        yield from circuit(p)
        yield from land(p)
        yield from vacate(p)
    sky.run(arrive(colt), ford.wait(1))
    around = (T, "Colt 1-1, Tower, go around, traffic on the runway.")
    wait = (T, "Colt 1-1, Tower, continue approach, runway 25 is occupied.")
    before = [DOWN_1500] if runway == "25" else []
    assert_heard(colt, before + [TO_TOWER, wait, around, LAND, VACATE])
    warned = [h for h in sky.heard if h.callsign == "Ford 2-1"]
    assert [h.text for h in warned] == [
        "Ford 2-1, Tower, you are on the runway without clearance, vacate "
        "immediately."]
    assert {h.policy for h in sky.heard if "go around" in h.text
            or "without clearance" in h.text} == {"emergency"}
    assert_never_two_at_once(sky)


def test_ai_traffic_on_the_runway_holds_a_lined_up_flight(airfield,
                                                          monkeypatch):
    sky = Sky(airfield, monkeypatch)
    colt, = sky.pilots

    def fly(p):
        yield from taxi_out(p)
        call(p, "Tower, Colt 1, at runway 25, ready for departure", T)
        truck = colt.unit()
        truck.callsign, truck.player = "Truck", ""
        truck.lat, truck.lon = p.runway(0.8)
        sky.state.ai = [truck]
        call(p, "Line up and wait runway 25, Colt 1", T)
        yield from p.go(p.runway(0.01), 10, p.airfield.elevation_ft)
        p.heading, p.speed = p.airfield.runway_heading(), 0
        yield from p.wait(5)
        assert p.heard() == []
        sky.state.ai = []
        yield from p.wait(5)
    sky.run(fly(colt))
    assert_heard(colt, [TAKEOFF])


# ---- warnings ----

def test_entering_the_zone_unannounced_is_warned_once_per_entry(airfield,
                                                                monkeypatch):
    sky = Sky(airfield, monkeypatch)
    colt, = sky.pilots
    colt.lat, colt.lon = colt.from_field(90, 14)
    colt.alt = 1200

    def fly(p):
        yield
        for _ in range(2):
            yield from p.go(p.from_field(90, 4), 300, 1200)
            yield from p.go(p.from_field(90, 14), 300, 1200)
    sky.run(fly(colt))
    assert len(colt.heard()) == 2
    assert all("entering controlled airspace without clearance" in text
               for _, text in colt.heard())
    assert {h.policy for h in sky.heard} == {"emergency"}


def test_climbing_through_the_ceiling_is_warned_once(airfield, monkeypatch):
    sky = Sky(airfield, monkeypatch)
    colt, = sky.pilots

    def fly(p):
        yield
        yield from p.go(p.runway(3), 250, 3000)
        yield from p.go(p.runway(-1), 250, 3000)
    sky.run(fly(colt))
    assert len(colt.heard()) == 1
    assert "you are above 1500 ft" in colt.heard()[0][1]


@pytest.mark.parametrize("clip", [None, "bust.wav"])
def test_a_tower_bust_is_answered_once(airfield, monkeypatch, clip):
    sky = Sky(airfield, monkeypatch)
    colt, = sky.pilots
    played = []
    tower = airfield.tower_pos
    sky.monitor.topgun_on, sky.monitor.topgun_bust_clip = True, clip
    sky.monitor.tower_position = lambda: tower
    sky.monitor.play_wav = lambda path, freq, controller, text: played.append(
        (controller, text))

    def fly(p):
        p.lat, p.lon = tower[0], tower[1] + 0.05
        p.alt = p.airfield.elevation_ft + 150
        yield
        for armed in (False, True):  # nothing happens without asking first
            if armed:
                p.brain._topgun_armed.add(p.callsign)
            yield from p.go((tower[0], tower[1] - 0.05), 480, p.alt)
            yield from p.go((tower[0], tower[1] + 0.05), 480, p.alt)
    sky.run(fly(colt))
    assert not sky.brain.topgun_armed("Colt 1-1")
    line = (T, f"Colt 1-1, {topgun.BUST_LINE}")
    spoken = [call for call in colt.heard() if topgun.BUST_LINE in call[1]]
    assert (played, spoken) == (([line], []) if clip else ([], [line]))


# ---- around the calls: the bridge, joining and leaving ----

def test_the_loop_survives_a_bridge_that_goes_down(airfield, monkeypatch):
    """No position, no call; the clearance comes when the bridge is back."""
    sky = Sky(airfield, monkeypatch)
    colt, = sky.pilots

    def fly(p):
        yield from taxi_out(p)
        call(p, "Tower, Colt 1, at runway 25, ready for departure", T)
        call(p, "Line up and wait runway 25, Colt 1", T)
        sky.state.down = True
        yield from p.go(p.runway(0.01), 10, p.airfield.elevation_ft)
        p.heading, p.speed = p.airfield.runway_heading(), 0
        yield from p.wait(5)
        assert p.heard() == []
        sky.state.down = False
        yield from p.wait(5)
    sky.run(fly(colt))
    assert_heard(colt, [TAKEOFF])


@pytest.mark.parametrize("bridge", ["down", "disabled"])
def test_readback_reminders_need_no_bridge(airfield, monkeypatch, bridge):
    sky = Sky(airfield, monkeypatch)
    colt, = sky.pilots

    def fly(p):
        yield
        if bridge == "down":
            sky.state.down = True
        else:
            sky.monitor.state = None
        call(p, "Ground, Colt 1, ready to copy clearance", G)
        yield from p.wait(30)
    sky.run(fly(colt))
    assert_heard(colt, [reminder(G)])


def test_joining_leaving_and_respawning(airfield, monkeypatch):
    """Every spawn starts a fresh flight; the radio setup is sent once."""
    sky = Sky(airfield, monkeypatch)
    colt, = sky.pilots
    spawns, recorded = [], []
    sky.monitor.map_service = SimpleNamespace(
        begin_spawn=lambda player, callsign, unit: spawns.append(
            ("begin", player, unit)),
        end_spawn=lambda player: spawns.append(("end", player)),
        record=lambda players: recorded.append(len(players)))

    def busy():
        return sky.brain._pilot("Colt 1-1").phase != Phase.IDLE

    sky.tick()
    sky.tick()
    sky.brain._pilot("Colt 1-1").phase = Phase.TAXI
    sky.tick()
    assert busy()
    assert sky.state.messages == [("Pilot", "radio setup")]
    assert sky.brain._pilot("Colt 1-1").origin_ramp == "Ramp South"

    colt.online = False
    sky.tick()
    colt.online = True
    sky.tick()
    assert not busy()
    assert len(sky.state.messages) == 2  # a new session is greeted again

    colt.unit_name = "Colt12"
    sky.tick()
    assert sky.brain.callsign_for_speaker("Pilot") == "Colt 1-2"
    assert len(sky.state.messages) == 2
    assert spawns == [("begin", "Pilot", "Colt11"), ("end", "Pilot"),
                      ("begin", "Pilot", "Colt11"), ("end", "Pilot"),
                      ("begin", "Pilot", "Colt12")]
    assert recorded == [1, 1, 1, 0, 1, 1]


def test_the_greeting_is_retried_until_it_arrives(airfield, monkeypatch):
    sky = Sky(airfield, monkeypatch)
    answers = [False, RuntimeError("no mission"), True]
    sent = []

    def message(text, **_):
        sent.append(text)
        answer = answers[len(sent) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer
    sky.state.message = message
    for _ in range(5):
        sky.tick()
    assert len(sent) == 3


# ---- a join readback that is never completed ----

@pytest.mark.parametrize("words", [
    "Left heading 190 to join via Entry East, Colt 1",  # wrong heading
    "Heading 260, Colt 1", "Colt 1, say again", "Control, Colt 1, radio check",
    "Colt 1, wind check", "Descend to 1500 feet, Colt 1", "Colt 1",
    "uh, stand by, Colt 1", "blah blah",
    "Never mind, Colt 1"])  # answered with silence
@pytest.mark.parametrize("bearing", [0, 90])
def test_an_arrival_always_gets_its_descent(airfield, monkeypatch, words,
                                            bearing):
    """One unfinished answer to the join, then silence all the way home."""
    sky = Sky(airfield, monkeypatch)
    colt, = sky.pilots

    def fly(p):
        yield
        p.lat, p.lon = p.from_field(bearing, 40)
        p.alt = p.cleared = 15000.0
        yield
        assert "to join via Entry East" in p.say(
            "Control, Colt 1, inbound 40 miles, angels 15", C)
        yield from p.wait(3)
        p.say(words, C)
        yield from p.go(p.gate("East"), 350)
    sky.run(fly(colt))
    down = [h.text for h in sky.heard if "descend" in h.text]
    assert down and "1500 feet" in down[-1]
    assert colt.closest >= 500
    assert colt.alt < 6000
    assert sum("no further readback" in h.text for h in sky.heard) <= 1
    assert "contact Tower" in sky.heard[-1].text or colt.told("Did you copy")
    assert_never_two_at_once(sky)


# ---- low over the runway ----

@pytest.mark.parametrize("height", [30, 100, 300])
def test_a_late_go_around_is_not_on_the_runway(airfield, monkeypatch, height):
    sky = Sky(airfield, monkeypatch)
    colt, = sky.pilots

    def fly(p):
        yield
        p.brain._pilot("Colt 1-1").phase = Phase.LANDING
        p.lat, p.lon = p.runway(-1)
        p.alt = airfield.elevation_ft + 300
        yield
        yield from p.go(p.runway(0), 140, airfield.elevation_ft + height)
        p.say("Colt 1, going around", T)
        yield from p.go(p.runway(0.4), 140, airfield.elevation_ft + height + 60)
        yield from p.go(p.runway(3), 140, airfield.elevation_ft + height + 60)
    sky.run(fly(colt))
    assert not [h for h in sky.heard if "without clearance" in h.text]
