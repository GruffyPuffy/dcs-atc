"""REC: what the pilots say to ATC is saved while the button in 8090 is on."""

import json
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import av
import numpy as np
import pytest

import srs_client
import viewer
from map_server import MapService, make_handler
from monitor import Monitor
from test_viewer_sessions import NOON, save
from voice_recorder import (AtcClip, NAME, OFF_TEXT, ON_TEXT, VoiceRecorder,
                            packet_samples)

FREQ = 270_000_000


def speech(seconds=1.0) -> list[bytes]:
    """The 40 ms packets SRS would send for this long a tone."""
    encoder = av.codec.CodecContext.create("libopus", "w")
    encoder.format, encoder.layout, encoder.sample_rate = "s16", "mono", 48000
    encoder.options = {"frame_duration": "40"}
    encoder.open()
    packets = []
    for n in range(round(seconds * 25)):
        wave = np.sin(np.arange(n * 1920, (n + 1) * 1920) * 0.05) * 9000
        frame = av.AudioFrame.from_ndarray(wave.astype(np.int16).reshape(1, -1),
                                           format="s16", layout="mono")
        frame.sample_rate = 48000
        packets += [bytes(packet) for packet in encoder.encode(frame)]
    return packets


@pytest.fixture
def recorder(tmp_path):
    return VoiceRecorder(tmp_path / "voice", lambda line: None)


def finish(recorder):
    recorder._queue.join()
    return sorted(path.name for path in recorder.folder.glob("*.ogg"))


def test_off_until_it_is_turned_on(recorder):
    assert not recorder.on
    assert recorder.save("Maverick", speech(0.2), NOON) == ""
    assert not recorder.folder.exists()


def test_a_call_is_saved_as_a_sound_file(recorder):
    recorder.turn(True)
    began = recorder.since + 1
    name = recorder.save("Maverick / Goose", speech(2.0), began)
    assert NAME.fullmatch(name) and name.endswith("_maverick-goose.ogg")
    assert finish(recorder) == [name]
    assert recorder.saved == 1
    with av.open(str(recorder.folder / name)) as file:
        frames = list(file.decode(audio=0))
    assert sum(f.samples for f in frames) / 48000 == pytest.approx(2.0, abs=0.05)
    assert max(np.abs(f.to_ndarray()).max() for f in frames) > 0.1  # not silence


def test_not_a_call_that_began_before_everybody_was_told(recorder):
    recorder.turn(True)
    assert recorder.save("Maverick", speech(0.2), recorder.since - 1) == ""


def test_a_restart_keeps_it_on_and_off_keeps_the_files(recorder):
    recorder.turn(True)
    recorder.save("Maverick", speech(0.2), recorder.since + 1)
    files = finish(recorder)
    again = VoiceRecorder(recorder.folder)
    assert again.payload() == recorder.payload() and again.saved == 1
    again.turn(False)
    assert not VoiceRecorder(recorder.folder).on
    assert finish(again) == files


def test_a_full_disk_loses_the_sound_only(recorder, monkeypatch):
    recorder.turn(True)

    def full(*_):
        raise OSError("No space left on device")
    monkeypatch.setattr("voice_recorder.write_ogg", full)
    recorder.save("Maverick", speech(0.2), recorder.since + 1)
    assert finish(recorder) == []
    monkeypatch.undo()
    name = recorder.save("Maverick", speech(0.2), recorder.since + 2)
    assert finish(recorder) == [name]


@pytest.mark.parametrize("first, samples", [
    (0b01001_000, 960), (0b01010_000, 1920), (0b01011_000, 2880),
    (0b01101_000, 960), (0b11111_000, 960), (0b11111_001, 1920)])
def test_the_length_of_a_packet(first, samples):
    assert packet_samples(bytes([first, 0])) == samples


def test_the_packets_of_two_pilots_stay_apart(monkeypatch):
    client = srs_client.SrsClient("127.0.0.1", 5002, "tower", [FREQ])
    client.clients = {"A": {"Name": "Maverick"}, "B": {"Name": "Iceman"}}
    monkeypatch.setattr(srs_client, "decode_voice_packet", lambda message: {
        "original_client_guid": chr(message[0]), "audio_part1_bytes": message,
        "frequencies": [float(FREQ)]})
    monkeypatch.setattr(client, "_decode_voice", lambda _guid, audio: audio)
    order = []
    client.on_transmission_packets = (
        lambda freq, who, packets, _duration: order.append((who, packets)))
    client.on_transmission_end = (
        lambda freq, who, pcm, _duration: order.append((who, pcm)))
    for message in (b"A1", b"B1", b"A2"):
        client._handle_voice(message)
    client._flush_rx_streams(srs_client.time.monotonic() + 1)
    assert order == [("Maverick", [b"A1", b"A2"]), ("Maverick", b"A1A2"),
                     ("Iceman", [b"B1"]), ("Iceman", b"B1")]
    assert not client._packets


# ---- what ATC says ----

@pytest.mark.parametrize("logged_first", [True, False])
def test_an_atc_call_gets_its_sound_when_it_goes_on_the_air(
        brain, airfield, tmp_path, recorder, logged_first):
    """The line is in the log before the call is sent, or just after."""
    recorder.turn(True)
    service = MapService(airfield, brain, None, debrief_dir=tmp_path)
    clip = AtcClip(recorder, "tower")

    def log():
        service.log_chatter("tx", 270.0, "tower", "Colt 1-1, Tower", "tower",
                            clip=clip)
    steps = [log, lambda: clip.on_air(speech(1.0))]
    for step in steps if logged_first else reversed(steps):
        step()
    line, = service.chatter()
    assert finish(recorder) == [line["sound"]]
    assert line["sound"].endswith("_atc-tower.ogg")
    assert line["seconds"] == pytest.approx(1.0, abs=0.1)
    # Not `ts`: the simulator tests leave the log with a clock of their own.
    assert abs(line["said_at"] - time.time()) < 5


def test_a_cancelled_clearance_has_no_sound(monkeypatch):
    client = srs_client.SrsClient("127.0.0.1", 5002, "tower", [FREQ])
    sent, pcm = [], bytes(3840 * 2)
    client.transmit(pcm, FREQ, label="Colt 1-1, cleared to land", to="Colt 1-1",
                    on_air=lambda packets: sent.append("land"))
    client.transmit(pcm, FREQ, label="Colt 1-1, go around", to="Colt 1-1",
                    on_air=lambda packets: sent.append("around"))
    client._udp = SimpleNamespace(sendto=lambda *_: None)
    client._running = True
    thread = threading.Thread(target=client._tx_loop, daemon=True)
    thread.start()
    for _ in range(100):
        if sent:
            break
        thread.join(0.05)
    client._running = False
    thread.join(2)
    assert sent == ["around"]
    assert not client._tx_on_air


# ---- the messages in the game ----

@pytest.fixture
def game():
    told, reach = [], {"Maverick", "Iceman"}

    def message(text, player, duration, mission):
        assert mission  # never to everybody by accident
        if player in reach:
            told.append((player, text))
        return player in reach
    rec = SimpleNamespace(on=False)
    monitor = Monitor.__new__(Monitor)
    monitor.recorder, monitor.told_rec = rec, set()
    monitor.state, monitor.log = SimpleNamespace(message=message), lambda line: None

    def tick(*online):
        told.clear()
        monitor._tell_recording(set(online))
        return list(told)
    return SimpleNamespace(rec=rec, tick=tick, reach=reach)


def test_everybody_is_told_once_when_it_is_turned_on_and_off(game):
    assert game.tick("Maverick", "Iceman") == []
    game.rec.on = True
    assert game.tick("Maverick", "Iceman") == [("Iceman", ON_TEXT),
                                               ("Maverick", ON_TEXT)]
    assert game.tick("Maverick", "Iceman") == []
    game.rec.on = False
    assert game.tick("Maverick", "Iceman") == [("Iceman", OFF_TEXT),
                                               ("Maverick", OFF_TEXT)]
    assert game.tick("Maverick", "Iceman") == []


def test_who_logs_in_later_is_told_and_a_lost_message_is_sent_again(game):
    game.rec.on = True
    assert game.tick("Maverick") == [("Maverick", ON_TEXT)]
    game.reach.remove("Iceman")  # still loading
    assert game.tick("Maverick", "Iceman") == []
    game.reach.add("Iceman")
    assert game.tick("Maverick", "Iceman") == [("Iceman", ON_TEXT)]


def test_who_leaves_and_comes_back_is_told_again(airfield, monkeypatch):
    from sky import Sky
    sky = Sky(airfield, monkeypatch)
    pilot = sky.pilots[0]
    sky.monitor.recorder = SimpleNamespace(on=True)
    pilot.on_final("25", 3.0)
    said = lambda: sum(ON_TEXT == text for _, text in sky.monitor.state.messages)
    sky.tick()
    sky.tick()
    assert said() == 1
    pilot.online = False
    sky.tick()
    pilot.online = True
    sky.tick()
    assert said() == 2


# ---- the button in 8090 ----

def test_the_button(brain, airfield, tmp_path, recorder):
    service = MapService(airfield, brain, None, debrief_dir=tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def press(body):
        request = urllib.request.Request(f"{base}/api/record", method="POST",
                                         data=json.dumps(body).encode())
        return json.load(urllib.request.urlopen(request))
    shown = lambda: json.load(urllib.request.urlopen(f"{base}/api/atc"))["recording"]
    try:
        assert shown() is None  # a bot that cannot record has no button
        with pytest.raises(urllib.error.HTTPError):
            press({"on": True})
        service.recorder = recorder
        assert shown() == {"on": False, "since": 0.0, "saved": 0}
        with pytest.raises(urllib.error.HTTPError):
            press({"on": "yes"})
        assert press({"on": True})["on"] and recorder.on and shown()["on"]
        assert not press({"on": False})["on"] and not recorder.on
    finally:
        server.shutdown()


# ---- the viewer ----

def test_the_radio_log_names_the_file(brain, airfield, tmp_path):
    service = MapService(airfield, brain, None, debrief_dir=tmp_path)
    service.log_chatter("rx", 270.0, "Maverick", "Tower, hello", "tower",
                        recording={"sound": "a.ogg", "said_at": 5.0})
    assert service.chatter()[0]["sound"] == "a.ogg"
    service.log_chatter("rx", 270.0, "Maverick", "Tower, hello", "tower")
    assert "sound" not in service.chatter()[1]


def test_the_viewer_plays_it_from_when_the_pilot_began(airfield, tmp_path, recorder):
    recorder.turn(True)
    name = recorder.save("Maverick", speech(1.0), recorder.since + 1)
    finish(recorder)
    gone = name.replace("maverick", "iceman")
    call = {"kind": "rx", "who": "A", "freq": 270.0, "controller": "tower",
            "ts": NOON + 70, "said_at": NOON + 60.0, "t": "12:01:10"}
    reply = dict(call, kind="tx", text="Colt 1-1, Tower", ts=NOON + 65)
    del reply["said_at"]
    flight = save(tmp_path, "A", "Colt 1-1", 0, 30, chatter=[
        reply, dict(call, text="recorded", sound=name),
        dict(call, text="deleted since", sound=gone),
        dict(call, text="no path", sound="../" + name)],
        debug_markers=[{"guid": "1", "note": "odd", "t": "12:02:00",
                        "sound": name, "said_at": NOON + 120.0}])
    calls = {entry["text"]: entry for entry in
             viewer.debrief_snapshot(tmp_path / flight, airfield, None)["chatter"]}
    assert list(calls) == ["recorded", "Colt 1-1, Tower", "deleted since",
                           "no path", "odd"]
    assert calls["recorded"]["ts"] == NOON + 60
    assert calls["recorded"]["sound"] == calls["odd"]["sound"] == name
    assert calls["odd"]["ts"] == NOON + 120
    assert "sound" not in calls["deleted since"] and "sound" not in calls["no path"]
    assert calls["deleted since"]["ts"] == NOON + 70

    server = viewer.start_viewer(airfield, 0, debrief_dir=tmp_path,
                                 credentials={"a": "b"})
    base = f"http://127.0.0.1:{server.server_address[1]}/api/voice/"

    def get(path, **headers):
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(base + path, headers=headers)) as answer:
                return answer.status, answer.headers["Content-Type"], answer.read()
        except urllib.error.HTTPError as error:
            return error.code, "", b""
    login = {"Authorization": "Basic YTpi"}
    try:
        assert get(name)[0] == 401
        status, kind, body = get(name, **login)
        assert (status, kind, body[:4]) == (200, "audio/ogg", b"OggS")
        for other in (gone, "rec.json", "../" + flight, "..%2F" + flight):
            assert get(other, **login)[0] == 404
    finally:
        server.shutdown()
