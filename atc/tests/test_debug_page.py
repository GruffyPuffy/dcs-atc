"""The kneeboard debug page: which flights have a page, and what it says."""

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import debug_page

from brain import Phase
from map_server import MapService, make_handler
from srs_client import SrsClient
from state_client import Aircraft


class FakeState:
    def __init__(self, *aircraft):
        self.units = list(aircraft)
        self.down = False

    def aircraft(self):
        if self.down:
            raise OSError("timed out")
        return list(self.units)

    all_units = aircraft


def _ac(player="Caveman", callsign="Colt 1", **kw):
    return Aircraft(**{**dict(
        callsign=callsign, player=player, type="F/A-18C", lat=42.18, lon=42.50,
        alt_ft=1200.0, heading=250.0, coalition=2, speed_kt=250.0), **kw})


@pytest.fixture
def service(brain, airfield):
    brain.remember_speaker("Caveman", "Colt 1")
    return MapService(airfield, brain, FakeState(_ac()))


def _flights(service):
    return service.debug_page.payload()["flights"]


def _only(service):
    """The one aircraft of the one flight."""
    ((ship,),) = [flight["ships"] for flight in _flights(service)]
    return ship


def _names(service):
    return [[ship["player"] for ship in flight["ships"]]
            for flight in _flights(service)]


def _fly(service, **callsigns):
    """These players are online; a callsign of "" is not known to the bot."""
    for player, callsign in callsigns.items():
        if callsign:
            service.brain.remember_speaker(player, callsign)
            service.brain._pilot(callsign)
    service.state.units = [_ac(player, player) for player in callsigns]


def test_page_shows_the_pilot_and_their_calls(service):
    service.brain._pilot("Colt 1").phase = Phase.INBOUND
    service.log_chatter("rx", 257.0, "Caveman", "Control, Colt 1, inbound",
                        "control")
    service.log_chatter("tx", 257.0, "control", "Colt 1, Control, go ahead",
                        "control")
    service.log_chatter("rx", 257.0, "Somebody", "Ford 2, inbound", "control")
    (flight,) = _flights(service)
    ship = _only(service)
    assert (flight["name"], ship["player"]) == ("Colt 1", "Caveman")
    assert ship["phase"] == "Inbound" and ship["online"]
    assert [call["kind"] for call in flight["calls"]] == ["rx", "tx"]


def test_the_numbers_of_the_wingmen_are_on_the_line_of_the_check_in(service):
    _fly(service, Al="Colt 1-1", Bo="Colt 1-2", Cy="Colt 1-3")
    for who, text, agency in (("Al", "Colt 1", "tower"), ("Bo", "2", "tower"),
                              ("Cy", "Three.", "tower"),
                              ("Al", "Colt 1", "control"), ("Bo", "Two", "control"),
                              ("Al", "Control, Colt 1-1, at 1500 ft", "control"),
                              ("Cy", "3", "stingray")):
        service.log_chatter("rx", 257.0, who, text, agency)
    (flight,) = _flights(service)
    assert [(call["text"], call["answers"]) for call in flight["calls"]] == [
        ("Colt 1", ["2", "3"]), ("Colt 1", ["2"]),
        ("Control, Colt 1-1, at 1500 ft", []), ("3", [])]


def test_a_formation_has_one_page_with_the_lead_first(service):
    _fly(service, Al="Ford 1-3", Bo="Ford 1-1", Cy="Ford 1-2", Di="Ford 2-1")
    flights = _flights(service)
    assert _names(service) == [["Bo", "Cy", "Al"], ["Di"]]
    assert [flight["name"] for flight in flights] == ["Ford 1", "Ford 2-1"]


def test_a_silent_wingman_is_on_the_page_of_the_lead(service):
    _fly(service, Al="Ford 1-1", Bo="")
    assert _names(service) == [["Al"], ["Bo"]]
    service.brain._formations.lead_of["Bo"] = "Ford 1-1"
    assert _names(service) == [["Al", "Bo"]]


def test_the_same_callsign_on_the_other_side_is_another_flight(service):
    _fly(service, Al="Ford 1-1", Bo="Ford 1-2")
    service.state.units[1].coalition = 1
    assert _names(service) == [["Al"], ["Bo"]]


def test_a_flight_keeps_its_page_when_others_come_and_go(service):
    _fly(service, Mags="Ford 1-1", Zed="Uzi 1-1")
    first, second = [flight["id"] for flight in _flights(service)]
    _fly(service, Adam="Colt 5-1", Bo="Uzi 1-2", Zed="Uzi 1-1")
    flights = _flights(service)
    assert [f["id"] for f in flights] == [first, second, second + 1]
    assert [f["online"] for f in flights] == [False, True, True]
    assert [s["player"] for s in flights[1]["ships"]] == ["Zed", "Bo"]


def test_the_page_of_a_flight_goes_a_while_after_all_have_left(service):
    _fly(service, Mags="Ford 1-1")
    (flight,) = _flights(service)
    service.state.units = []
    service.brain.speaker_callsigns.clear()  # the bot forgets them
    assert [(f["online"], f["name"]) for f in _flights(service)] == [
        (False, "Ford 1-1")]
    service.debug_page._flights[0].seen_at -= 100
    assert _flights(service) == []
    _fly(service, Mags="Ford 1-1")
    assert _flights(service)[0]["id"] != flight["id"]


def test_joining_a_flight_leaves_no_empty_page(service):
    _fly(service, Al="Ford 1-1", Bo="")
    assert len(_flights(service)) == 2
    _fly(service, Al="Ford 1-1", Bo="Ford 1-2")
    assert _names(service) == [["Al", "Bo"]]


def test_auto_is_the_online_flight_that_called_last(service):
    _fly(service, Adam="Ford 1-1", Zed="Uzi 1-1")
    page = service.debug_page.payload()
    assert page["auto"] == page["flights"][0]["id"]  # nobody called yet
    service.log_chatter("rx", 250.0, "Zed", "radio check", "ground")
    page = service.debug_page.payload()
    assert page["auto"] == page["flights"][1]["id"]
    service.state.units = []
    assert service.debug_page.payload()["auto"] is None


@pytest.mark.parametrize("change, on_ground", [
    ({"alt_ft": 150.0, "speed_kt": 0.0}, True),
    ({"alt_ft": 150.0, "speed_kt": 140.0}, True),  # the takeoff roll
    ({"alt_ft": 900.0}, False),
    ({"alt_ft": 150.0, "lat": 42.6}, False)])  # low, but somewhere else
def test_on_the_ground_at_the_field(service, change, on_ground):
    service.state.units = [_ac(**change)]
    assert _only(service)["on_ground"] is on_ground


def test_both_seats_of_an_aircraft_are_shown(service):
    """Also the one in the back who never said a word."""
    service.srs_clients = lambda: {"caveman": [250.0], "Goose": [270.0],
                                   "Mags": [250.0]}
    service.srs_seats = lambda: {"Goose": (77, 1), "caveman": (77, 0),
                                 "Mags": (78, 0)}
    service.brain._pilot("Colt 1").pending_handoff_to = "tower"
    assert [(who["name"], who["tuned"]) for who in _only(service)["crew"]] == [
        ("caveman", False), ("Goose", True)]
    service.log_chatter("rx", 270.0, "Goose", "tower, radio check", "tower")
    (flight,) = _flights(service)
    assert [call["who"] for call in flight["calls"]] == ["Goose"]


@pytest.mark.parametrize("code, listed, same", [
    ("0204", "Colt 2-1", False), ("0301", "Adder 1-2", False),
    ("1200", "", False), ("", "", False)])
def test_the_transponder_is_shown_with_whose_code_it_is(service, code, listed,
                                                       same):
    squawk = {"code": code, "status": "on"}
    service.srs_transponders = lambda: {"Caveman": squawk}
    ship = _only(service)
    assert ship["squawk"] == {**squawk, "listed": listed, "same": same}
    assert ship["callsign"] == "Colt 1"  # the code changes nothing


def test_the_transponder_of_the_right_flight(service):
    _fly(service, Al="Adder 1-2", Bo="Adder 1-1")
    service.srs_transponders = lambda: {
        "Al": {"code": "0301", "status": "on"}}
    (flight,) = _flights(service)
    assert [(ship["callsign"], ship["squawk"] and ship["squawk"]["same"])
            for ship in flight["ships"]] == [("Adder 1-1", None),
                                             ("Adder 1-2", True)]


def test_seats_from_srs():
    client = SrsClient("127.0.0.1", 5002, "bot", [257e6])

    def update(guid, name, seat, **info):
        client.clients[guid] = {"ClientGuid": guid, "Name": name, "Seat": seat,
                                **({"RadioInfo": info} if info else {})}
    update("a", "Al", 0, unitId=77)
    update("b", "Bo", 1, unitId=77)
    update("c", "On the ground", 0, unitId=100000001)
    update("d", "Nowhere", 0, unitId=0)
    assert client.seats() == {"Al": (77, 0), "Bo": (77, 1)}
    update("b", "Bo", 1)  # an update without the radios
    assert client.seats()["Bo"] == (77, 1)


@pytest.mark.parametrize("changes, waiting", [
    ({"pending_handoff_to": "tower"}, "check-in with Tower on channel 7"),
    ({"readback_pending": True}, "readback"),
    ({"ground_info_readback_required": True}, "readback of runway and QNH"),
    ({"phase": Phase.INBOUND, "arrival_join_issued": True},
     "readback of the join"),
    ({"awaiting_takeoff": True}, "runway free for takeoff"),
    ({}, ""),
])
def test_what_atc_is_waiting_for(service, changes, waiting):
    pilot = service.brain._pilot("Colt 1")
    for name, value in changes.items():
        setattr(pilot, name, value)
    assert _only(service)["waiting"] == waiting


def test_an_answered_descent_is_not_waited_for(service):
    pilot = service.brain._pilot("Colt 1")
    pilot.last_controller = pilot.checked_in_at = "control"
    pilot.readback_pending = True
    service.log_chatter("tx", 257.0, "control",
                        "Colt 1, Control, descend to 1500 feet.", "control")
    assert _only(service)["waiting"] == "readback"
    service.log_chatter("rx", 257.0, "Caveman", "Descend 1500, Colt 1",
                        "control")
    assert _only(service)["waiting"] == ""


def test_clearance_is_shown_only_while_its_readback_is_owed(service):
    pilot = service.brain._pilot("Colt 1")
    pilot.checked_in_at = pilot.last_controller = "tower"
    pilot.last_clearance = "Colt 1, cleared to land; runway 25"
    pilot.readback_pending = True
    page = _only(service)
    assert page["clearance"] == pilot.last_clearance
    assert not any("cleared to land" in part for part in page["details"])
    pilot.readback_pending = False
    assert _only(service)["clearance"] == ""


@pytest.mark.parametrize("clients, tuned, on_srs", [
    ({"Caveman": [250.0, 270.0]}, True, True),
    ({"Caveman": [250.0]}, False, True),
    ({"Somebody": [270.0]}, None, False),
    ({}, None, True)])  # nothing known from SRS at all
def test_radio_of_the_expected_agency(service, clients, tuned, on_srs):
    service.brain._pilot("Colt 1").pending_handoff_to = "tower"
    service.srs_clients = lambda: clients
    ship = _only(service)
    assert (ship["mhz"], ship["channel"]) == (270.0, "7")
    (who,) = ship["crew"]
    assert who["tuned"] is tuned and who["on_srs"] is on_srs


@pytest.mark.parametrize("agency, freqs, on", [
    ("tower", ["ground"], "Ground"),
    ("tower", ["stingray", 251.0, "ground"], "Ground/Stingray"),
    ("tower", [251.0, 30.0], "251"), ("tower", [127.525], "127.525"),
    ("tower", [], "no frequency"), ("tower", ["tower", "ground"], "")])
def test_wrong_radio_tells_what_they_listen_to(service, agency, freqs, on):
    mhz = {"ground": service.airfield.ground_frequency_mhz,
           "tower": service.airfield.frequency_mhz,
           "stingray": service.airfield.stingray_frequency_mhz}
    service.brain._pilot("Colt 1").pending_handoff_to = agency
    service.srs_clients = lambda: {"Caveman": [mhz.get(f, f) for f in freqs]}
    (who,) = _only(service)["crew"]
    assert who["on"] == on


def test_positions_come_from_the_radar_monitor_and_show_their_age(service):
    service.record([_ac(alt_ft=5000.0)])
    service.state.down = True  # not asked while the monitor is fresh
    data = service.debug_page.payload()
    assert data["error"] == "" and data["flights"][0]["ships"][0]["alt_ft"] == 5000
    seen_at, players = service.live_players
    service.live_players = (seen_at - 60, players)
    data = service.debug_page.payload()
    assert "timed out" in data["error"] and data["age_s"] >= 60


def test_a_replay_on_the_map_does_not_stop_the_live_page(service):
    service.replay = True
    assert _only(service)["online"]


def test_page_is_served(service):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        def get(path):
            return urllib.request.urlopen(url + path).read()
        assert json.loads(get("/api/debug"))["airfield"] == "Kutaisi"
        assert set(json.loads(get("/api/debug/airfield"))["gates"]) == {
            "East", "West", "South", "North"}
        assert b"debug.js" in get("/debug?flight=3")
        assert b"SetPages" in get("/debug.js")
        # The test page puts its stand-in right before this script.
        assert b'<script src="debug.js">' in get("/debug")
        assert b'<script src="debug.js">' in get("/debug/test")
    finally:
        server.shutdown()


def test_people_see_the_call_as_the_bot_understood_it(service):
    service.log_chatter("rx", 270.0, "Caveman", "Tower, Cold one", "tower")
    service.understood("Caveman", "Tower, Cold one", "Tower, Colt 1")
    (flight,) = _flights(service)
    assert flight["calls"][0]["text"] == "Tower, Colt 1"
    # What speech recognition wrote is kept: `cases.py` replays it.
    (entry,) = service.chatter()
    assert (entry["text"], entry["understood"]) == ("Tower, Cold one", "Tower, Colt 1")


def test_each_agency_has_its_own_calls(service):
    service.log_chatter("rx", 249.5, "Caveman", "Ground, Colt 1", "ground")
    service.log_chatter("rx", 270.0, "Goose", "Tower, Ford 2", "tower")
    agencies = service.debug_page.payload()["agencies"]
    assert {agency: [call["text"] for call in calls]
            for agency, calls in agencies.items()} == {
        "ground": ["Ground, Colt 1"], "tower": ["Tower, Ford 2"],
        "control": [], "stingray": []}


def test_who_has_the_runway(service, airfield):
    _fly(service, Al="Colt 1", Bo="Ford 1", Cy="Dodge 1")
    lat, lon = airfield.runways["25"]
    other = airfield.runways["07"]
    ground = airfield.elevation_ft
    service.state.units = [
        _ac("Al", "Al", lat=(lat + other[0]) / 2, lon=(lon + other[1]) / 2,
            alt_ft=ground, speed_kt=20.0),
        _ac("Bo", "Bo", lat=lat, lon=lon + 0.004, alt_ft=ground, speed_kt=0.0),
        _ac("Cy", "Cy", lat=42.4, lon=42.9)]
    service.brain._pilot("Ford 1").awaiting_takeoff = True
    assert service.debug_page.payload()["taken"] == {
        "on_it": ["Colt 1"], "landing": [], "waiting": ["Ford 1"]}


@pytest.mark.parametrize("agency, state, note", [
    ("ground", dict(phase=Phase.TAXI, exit_gate="Exit West", last_clearance=
                    "Colt 1, Ground, cleared taxi Sierra Echo and hold short runway 25."),
     "via Sierra Echo · Exit West"),
    ("tower", dict(phase=Phase.LANDING, break_cleared=True, cleared_landing=True),
     "cleared to land"),
    ("control", dict(phase=Phase.INBOUND, entry_gate="Entry East",
                     arrival_join_heading="260", descend_issued=True),
     "Entry East · heading 260 · down to 1500 ft"),
    ("stingray", dict(phase=Phase.AIRBORNE), "no radar contact yet"),
])
def test_what_the_agency_has_given(service, agency, state, note):
    pilot = service.brain._pilot("Colt 1")
    for key, value in {**state, "last_controller": agency}.items():
        setattr(pilot, key, value)
    assert _only(service)["note"] == note


def test_awacs_sees_contacts_tankers_and_tasks(service):
    service.brain.set_bullseye(42.0, 42.0)
    service.brain._pilot("Colt 1").stingray_training_tasks = [
        dict(target_lat=42.5, target_lon=43.0, radius_nm=3, bearing="131",
             range="24", angels=12, completed=done) for done in (True, False)]
    ai = dict(player="", category=0, alt_ft=20000.0, speed_kt=300.0)
    service.state.units += [
        _ac(callsign="Bandit 1", type="MiG-29S", lat=43.0, lon=42.0, **{**ai, "coalition": 1}),
        _ac(callsign="Bandit 2", type="MiG-29S", lat=43.01, lon=42.0, **{**ai, "coalition": 1}),
        _ac(callsign="TEXACO2 102Y", type="KC-135", lat=42.5, lon=42.5, **ai)]
    page = service.debug_page.payload()
    ((group,), (tanker,)) = page["picture"].values()
    assert (group["size"], group["angels"], tanker["name"]) == (2, 20, "Texaco 2")
    ((ship,),) = [flight["ships"] for flight in page["flights"]]
    assert [(task["open"], task["completed"], task["text"]) for task in ship["tasks"]] == [
        (False, True, "131 for 24 · A12"), (True, False, "131 for 24 · A12")]


@pytest.mark.parametrize("agency, answered, waiting", [
    ("tower", False, "readback"), ("tower", True, ""), ("control", True, ""),
    ("ground", True, "readback")])  # Ground says "readback correct"
def test_a_good_readback_is_no_longer_waited_for(service, agency, answered, waiting):
    pilot = service.brain._pilot("Colt 1")
    pilot.last_controller, pilot.readback_pending = agency, True
    assert debug_page.waiting_for(service.brain, pilot, {}, answered) == waiting


def test_a_flight_at_the_tanker(service, airfield):
    service.srs_clients = lambda: {"Caveman": [999.0]}
    pilot = service.brain._pilot("Colt 1")
    pilot.last_controller = "stingray"
    assert _only(service)["tanker"] == ""
    assert _only(service)["crew"][0]["tuned"] is False
    pilot.with_tanker = "Texaco 2"
    ship = _only(service)
    assert (ship["tanker"], ship["channel"]) == ("Texaco 2", "20")
    assert ship["crew"][0]["tuned"] is None
