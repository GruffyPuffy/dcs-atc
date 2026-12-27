"""The viewer shows everybody who flew at the same time as one session."""

import base64
import gzip
import json
import shutil
import subprocess
import time
import urllib.error
import urllib.request

import pytest

import viewer

NOON = time.mktime((2026, 12, 26, 12, 0, 0, 0, 0, -1))


def save(folder, pilot, callsign, start, end, calls=(), **more):
    """A debrief from `start` to `end`, in minutes after noon."""
    at = NOON + start * 60
    name = (f"tracks_kutaisi_{pilot.lower()}_{callsign.lower().replace(' ', '-')}"
            f"_{time.strftime('%Y%m%d-%H%M%S', time.localtime(at))}.json")
    path = [[42.17, 42.48 + n / 100, 1000 * n, "tower", at + n * (end - start) * 20,
             200, 250] for n in range(4)]
    (folder / name).write_text(json.dumps({
        "player": pilot, "callsign": callsign,
        "tracks": {pilot: path[:1], callsign: path},
        "comms": {callsign: [{"kind": "rx", "text": "hello", "t": "12:00:00",
                              "lat": 42.17, "lon": 42.48}]},
        "chatter": [{"ts": NOON + minute * 60, "t": "x", "kind": "rx",
                     "who": pilot, "text": text, "freq": 270.0,
                     "controller": "tower"} for minute, text in calls],
        **more}))
    return name


def groups(folder):
    return [[flight["callsign"] for flight in session["flights"]]
            for session in viewer.list_sessions(folder)]


def test_flights_that_overlap_are_one_session(tmp_path):
    """Colt and Echo never met, but Ford flew with both."""
    save(tmp_path, "A", "Colt 1-1", 0, 30)
    save(tmp_path, "B", "Ford 2-1", 20, 60)
    save(tmp_path, "C", "Echo 2-1", 50, 90)
    save(tmp_path, "D", "Adder 1-1", 120, 150)
    assert groups(tmp_path) == [["Adder 1-1"],
                                ["Colt 1-1", "Ford 2-1", "Echo 2-1"]]
    session = viewer.list_sessions(tmp_path)[1]
    assert session["time"] == "2026-12-26 12:00-13:30"
    assert [f["time"] for f in session["flights"]] == [
        "12:00-12:30", "12:20-13:00", "12:50-13:30"]


@pytest.mark.parametrize("pause, sessions", [(4, 1), (6, 2)])
def test_crashed_and_back_again_is_the_same_session(tmp_path, pause, sessions):
    save(tmp_path, "A", "Colt 1-1", 0, 30)
    save(tmp_path, "A", "Colt 1-1", 30 + pause, 60)
    assert len(viewer.list_sessions(tmp_path)) == sessions


def test_who_is_parked_and_talks_is_still_there(tmp_path):
    """No trail then; the radio tells."""
    save(tmp_path, "A", "Colt 1-1", 0, 10, calls=[(40, "Ground, Colt 1")])
    save(tmp_path, "B", "Ford 2-1", 38, 60)
    assert len(viewer.list_sessions(tmp_path)) == 1


def test_the_id_stays_while_others_join(tmp_path):
    save(tmp_path, "A", "Colt 1-1", 0, 30)
    before = viewer.list_sessions(tmp_path)[0]["id"]
    save(tmp_path, "B", "Ford 2-1", 20, 60)
    assert [s["id"] for s in viewer.list_sessions(tmp_path)] == [before]


def test_a_file_that_grows_is_read_again(tmp_path):
    save(tmp_path, "A", "Colt 1-1", 0, 30)
    assert viewer.list_sessions(tmp_path)[0]["time"].endswith("12:00-12:30")
    save(tmp_path, "A", "Colt 1-1", 0, 100)
    assert viewer.list_sessions(tmp_path)[0]["time"].endswith("12:00-13:40")


def test_damaged_and_empty_files_do_not_hide_the_others(tmp_path):
    save(tmp_path, "A", "Colt 1-1", 0, 30)
    save(tmp_path, "B", "Ford 2-1", 0, 30, tracks={})
    for number, text in enumerate(("{", "[]", '{"tracks": {"x": 1}}')):
        (tmp_path / f"tracks_kutaisi_x_y_20261226-13000{number}.json"
         ).write_text(text)
    assert groups(tmp_path) == [["Colt 1-1"]]


def test_files_from_before_the_points_had_a_time(tmp_path):
    """The day is in the name, the time in the radio log. That may start with
    calls from before the flight, which must not end up on the next day."""
    name = save(tmp_path, "A", "Colt 1-1", 0, 30)
    data = json.loads((tmp_path / name).read_text())
    for track in data["tracks"].values():
        track[:] = [point[:4] for point in track]
    data["chatter"] = [{"t": t, "kind": "rx", "who": "A", "text": t,
                        "freq": 270.0} for t in ("11:40:00", "12:25:00")]
    (tmp_path / name).write_text(json.dumps(data))
    assert viewer.list_sessions(tmp_path)[0]["time"].endswith("12:00-12:25")


def test_one_radio_log_in_the_order_of_time(tmp_path, airfield):
    """A call in two files was made once, and belongs to both flights."""
    both = (25, "Kutaisi information Kilo")
    names = [save(tmp_path, "A", "Colt 1-1", 0, 30, [(21, "one"), (29, "four")]),
             save(tmp_path, "B", "Ford 2-1", 20, 60, [(22, "two")])]
    for name in names:
        data = json.loads((tmp_path / name).read_text())
        data["chatter"].append({"ts": NOON + both[0] * 60, "kind": "tx",
                                "who": "ATC", "text": both[1], "freq": 270.5})
        (tmp_path / name).write_text(json.dumps(data))
    log = viewer.session_snapshot([tmp_path / n for n in names], airfield,
                                  None)["chatter"]
    assert [call["text"] for call in log] == ["one", "two", both[1], "four"]
    assert [call["flights"] for call in log] == [
        names[:1], names[1:], names, names[:1]]


def test_debug_marks_are_in_the_log_and_model_questions_apart(tmp_path, airfield):
    """A mark is saved with everybody who was there, but was said once."""
    def mark(guid, clock, callsign, note):
        return {"guid": guid, "t": clock, "callsign": callsign, "note": note,
                "lat": 42.1, "lon": 42.9}
    both = "why this?"
    names = [save(tmp_path, "A", "Colt 1-1", 0, 30, [(1, "one"), (15, "three")],
                  debug_markers=[mark("M1", "12:10:00", "Colt 1-1", both),
                                 mark("M2", "12:20:00", "Colt 1-1", "")]),
             save(tmp_path, "B", "Ford 2-1", 0, 30,
                  debug_markers=[mark("M1", "12:10:00", "Ford 2-1", both)])]
    data = json.loads((tmp_path / names[0]).read_text())
    data["chatter"].append({"ts": NOON + 60, "kind": "llm_request", "who": "x",
                            "text": "{}", "freq": 1.0, "controller": "tower"})
    (tmp_path / names[0]).write_text(json.dumps(data))
    log = viewer.session_snapshot([tmp_path / n for n in names], airfield,
                                  None)["chatter"]
    assert [(c["text"], c["controller"]) for c in log] == [
        ("one", "tower"), ("{}", "debug"), (both, "mark"), ("three", "tower"),
        ("Look at this", "mark")]
    first, second = (c for c in log if c["kind"] == "debug")
    assert (first["callsign"], first["flights"]) == ("", names)
    assert first["ts"] == NOON + 600 and first["lat"] == 42.1
    assert (second["callsign"], second["flights"]) == ("Colt 1-1", names[:1])


def test_who_flew_twice_has_two_paths(tmp_path, airfield):
    task = {"stingray_training_tasks": {"Colt 1-1": [{"task_id": 1}]}}
    names = [save(tmp_path, "A", "Colt 1-1", 0, 30),
             save(tmp_path, "A", "Colt 1-1", 33, 60, **task)]
    data = viewer.session_snapshot([tmp_path / n for n in names], airfield, None)
    assert [(ac["callsign"], ac["flight"]) for ac in data["aircraft"]] == [
        ("A", names[0]), ("Colt 1-1", names[0]),
        ("A (2)", names[1]), ("Colt 1-1 (2)", names[1])]
    assert list(data["stingray_training_tasks"]) == ["Colt 1-1 (2)"]


@pytest.fixture
def site(tmp_path, airfield):
    save(tmp_path, "A", "Colt 1-1", 0, 30)
    save(tmp_path, "B", "Ford 2-1", 20, 60)
    server = viewer.start_viewer(airfield, 0, debrief_dir=tmp_path,
                                 credentials={"me": "secret"})
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def get(url, login=True, **headers):
    if login:
        headers["Authorization"] = "Basic " + base64.b64encode(
            b"me:secret").decode()
    try:
        with urllib.request.urlopen(
                urllib.request.Request(url, headers=headers), timeout=5) as got:
            return got.status, got.headers, got.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()


def test_the_page_gets_a_session(site):
    sessions = json.loads(get(f"{site}/api/sessions")[2])["sessions"]
    url = f"{site}/api/session/{sessions[0]['id']}"
    status, headers, plain = get(url)
    assert status == 200 and headers["Content-Encoding"] is None
    status, headers, packed = get(url, **{"Accept-Encoding": "gzip"})
    assert headers["Content-Encoding"] == "gzip"
    assert gzip.decompress(packed) == plain
    data = json.loads(plain)
    assert data["session"] == sessions[0]
    assert {ac["flight"] for ac in data["aircraft"]} == {
        flight["name"] for flight in sessions[0]["flights"]}


@pytest.mark.parametrize("wanted", [
    "", "x", "20261226-000000", "../viewer.py", "..%2f.viewer-auth.json"])
def test_no_other_session_and_no_other_file(site, wanted):
    assert get(f"{site}/api/session/{wanted}")[0] == 404


def test_sessions_need_the_login(site):
    assert get(f"{site}/api/sessions", login=False)[0] == 401
    assert get(f"{site}/api/session/20261226-120000", login=False)[0] == 401


def test_the_page_knows_the_clock_of_the_server(site):
    """The server may be on UTC, and the reader in Sweden."""
    session = json.loads(get(f"{site}/api/sessions")[2])["sessions"][0]
    data = json.loads(get(f"{site}/api/session/{session['id']}")[2])
    assert data["clock_offset_s"] == time.localtime(NOON).tm_gmtoff  # no calls

    midnight = 1798243200.0  # UTC
    for t, ts, offset in (("18:00:00", 18 * 3600, 0),
                          ("19:00:01", 18 * 3600, 3600),
                          ("00:30:00", 23.5 * 3600, 3600),
                          ("22:59:59", 3 * 3600, -4 * 3600)):
        calls = [{"t": "x", "ts": 1.0}, {"t": t, "ts": midnight + ts}]
        assert viewer._clock_offset_s(calls, NOON) == offset


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_where_an_aircraft_was_at_a_moment():
    """Between two points; not in a gap, and not on the way of a jump."""
    script = """
const fs = require('fs');
global.document = { addEventListener() {} };
global.window = {};
global.PATH_JUMP_NM = 2.5;
global.nmBetween = (a, b) => Math.hypot(b[0] - a[0], b[1] - a[1]) * 60;
const placeAt = new Function(
  fs.readFileSync('WEB/playback.js', 'utf8') + ';return placeAt')();
const path = [[42, 42, 1000, 'tower', 100, 200, 350],
              [42.01, 42, 2000, 'tower', 102, 300, 10],
              [42.02, 42, 2000, 'tower', 162, 300, 10],
              [44, 42, 2000, 'tower', 163, null, 10]];
console.log(JSON.stringify([99, 100, 101, 130, 162.5, 165, 167].map((t) => {
  const at = placeAt(path, t);
  return at && [at.lat, at.alt, at.speed, at.heading % 360];
})));
""".replace("WEB", str(viewer.WEB))
    got = json.loads(subprocess.run(["node", "-e", script], check=True,
                                    capture_output=True, text=True).stdout)
    assert got == [None, [42, 1000, 200, 350],
                   [pytest.approx(42.005), 1500, 250, 0], None,
                   [42.02, 2000, 300, 10], [44, 2000, None, 10], None]


def test_openstreetmap_is_told_which_site_it_is(site):
    """Else its tiles are pictures that say "Access blocked"."""
    assert get(f"{site}/")[1]["Referrer-Policy"] == "strict-origin"
    assert get(f"{site}/api/sessions")[1]["Referrer-Policy"] == "no-referrer"


def test_the_page_gets_its_scripts(site):
    page = get(f"{site}/")[2].decode()
    for script in ("/map.js", "/balloons.js", "/playback.js", "/viewer.js"):
        assert f'src="{script}"' in page
        assert get(f"{site}{script}")[0] == 200


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
@pytest.mark.parametrize("kind, text, issue", [
    ("tx", "Colt 1-1, Tower, say again.", "again"),
    ("tx", "Colt 1-1, Control, I could not decode that picture. Say the "
           "reference, bearing, and range again.", "again"),
    ("rx", "Stingray, Echo 2, say again.", "again"),
    ("tx", "Colt 1-1, Ground, negative, taxi route Echo.", "wrong"),
    ("tx", "Colt 1-1, Tower, you are above 1500 ft, reduce altitude immediately.",
     "wrong"),
    ("tx", "Colt 1-1, Stingray, negative, no tanker on radar.", ""),
    ("rx", "Negative, Colt 1", ""),
    ("tx", "Colt 1-1, Tower, go around, traffic on the runway.", "around"),
    ("rx", "Colt 1, going around", "around"),
    ("debug", "I was not handled correctly", "mark"),
    ("tx", "Colt 1-1, Ground, readback correct.", ""),
    ("tx", "Colt 1-1, Tower, wind 210, 8 knots, runway 25, cleared to land.", "")])
def test_what_went_wrong_is_marked(kind, text, issue):
    script = ("const issueOf = new Function(require('fs').readFileSync("
              f"{json.dumps(str(viewer.WEB / 'balloons.js'))}, 'utf8')"
              " + ';return issueOf')();"
              f"console.log(issueOf({json.dumps({'kind': kind, 'text': text})}))")
    got = subprocess.run(["node", "-e", script], check=True, capture_output=True,
                         text=True).stdout
    assert got.strip() == issue
