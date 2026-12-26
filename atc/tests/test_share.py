"""The debug page for friends: who gets it, and that nothing else gets out."""

import json
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import share
import viewer
from airspace import Airspace

FIELD = {"name": "Kutaisi", "overlay": {"url": "/overlays/Kutaisi.png", "bounds": []},
         "basemap": {"name": "dcs", "url": "http://dcsmaps.com/caucasus/{z}/{x}/{y}.png"}}


@pytest.fixture
def bot():
    """Stands in for the bot's own map server, and notes what it is asked."""
    asked, on_srs = [], ["Goose", "Åke / 2-1"]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            asked.append(self.path)
            body = json.dumps(FIELD if self.path.endswith("airfield") else
                              {"flights": [], "on_srs": on_srs}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.asked, server.on_srs = asked, on_srs
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    yield server
    server.shutdown()


@pytest.fixture
def site(bot, tmp_path, monkeypatch):
    monkeypatch.setattr(viewer, "_proxy_tile", lambda service, url: url.encode())
    server = viewer.start_viewer(Airspace.load().get("Kutaisi"), 0,
                                 debrief_dir=tmp_path / "debrief",
                                 credentials={"me": "secret"}, bot_url=bot.url)
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    yield server
    server.shutdown()


def _get(site, path, login=False):
    request = urllib.request.Request(site.url + path, headers={
        "Accept": "application/json",
        **({"Authorization": "Basic bWU6c2VjcmV0"} if login else {})})
    try:
        with urllib.request.urlopen(request, timeout=5) as answer:
            return answer.status, answer.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def _links(site):
    status, body = _get(site, "/api/links", login=True)
    assert status == 200
    return {link["name"]: link["path"].removesuffix("/debug")
            for link in json.loads(body)["links"]}


def test_only_who_has_logged_in_sees_the_links(site):
    assert _get(site, "/api/links")[0] == _get(site, "/live")[0] == 401
    assert _links(site).keys() == {"Goose", "Åke / 2-1"}


def test_a_link_gives_the_page_and_its_data_without_login(site):
    for base in _links(site).values():
        for page, words in (("/debug", b'src="debug.js"'), ("/debug.js", b"SetPages"),
                            ("/debug/test", b'<base href="..">')):
            status, body = _get(site, base + page)
            assert status == 200 and words in body
        assert _get(site, base + "/api/debug") == (200, b'{"flights":[]}')
        field = json.loads(_get(site, base + "/api/debug/airfield")[1])
        assert field["overlay"]["url"] == "overlays/Kutaisi.png"
        assert field["basemap"]["url"].startswith("tiles/http://dcsmaps.com/")


@pytest.mark.parametrize("name, link", [
    ("Caveman", "Caveman"), ("[MA] frefeh", "MA_frefeh"), ("Åke / 2-1", "Ake_2_1")])
def test_links_are_readable(name, link):
    assert share.DebugShare("").path_for(name) == f"/k/{link}/debug"


def test_the_name_may_be_typed_in_any_way(site):
    for name in ("Goose", "goose", "ake_2_1", "%C3%85ke%20%2F%202-1"):
        assert _get(site, f"/k/{name}/api/debug")[0] == 200


def test_somebody_else_only_hears_that_they_are_not_on_srs(site):
    assert _get(site, "/k/Maverick/debug")[0] == 200
    status, body = _get(site, "/k/Maverick/api/debug")
    assert status == 403 and json.loads(body).keys() == {"error"}
    assert _get(site, "/k/Maverick/tiles/http://dcsmaps.com/caucasus/9/310/321.png")[0] == 404
    for nobody in ("/k/", "/k//debug", "/k/_/debug", f"/k/{'x' * 99}/debug"):
        assert _get(site, nobody)[0] == 404


@pytest.mark.parametrize("path", [
    "/api/atc", "/api/control/stop", "/api/control/restart", "/api/debriefs", "/",
    "/map.js", "/../api/atc", "/api/debug/../atc", "/overlays/../../viewer.py",
    "/overlays/..%2f..%2fviewer.py", "/tiles/http://127.0.0.1:8090/api/atc",
    "/tiles/http://dcsmaps.com/cgi-bin/mapserv?x=1", "/tiles/http://dcsmaps.com/caucasus/1/2/../3.png"])
def test_nothing_else_comes_through(site, bot, path):
    base = _links(site)["Goose"]
    assert _get(site, base + path)[0] == 404
    assert set(bot.asked) <= {"/api/debug", "/api/debug/airfield"}


def test_with_a_login_you_can_watch_without_srs(site, bot):
    bot.on_srs.clear()
    for path in ("debug", "debug/test", "debug.js", "api/debug", "api/debug/airfield",
                 "tiles/http://dcsmaps.com/caucasus/9/310/321.png"):
        assert _get(site, f"/watch/{path}")[0] == 401
        assert _get(site, f"/watch/{path}", login=True)[0] == 200
    assert json.loads(_get(site, "/watch/api/debug", login=True)[1]) == {"flights": []}
    for path in ("api/control/stop", "api/atc", "tiles/http://127.0.0.1:8090/api/atc"):
        assert _get(site, f"/watch/{path}", login=True)[0] == 404
    assert set(bot.asked) <= {"/api/debug", "/api/debug/airfield"}


def test_the_help_and_all_its_pictures_are_there_after_login(site):
    assert _get(site, "/help")[0] == _get(site, "/help/tower.webp")[0] == 401
    status, body = _get(site, "/help", login=True)
    pictures = re.findall(r'src="(/help/[^"]+)"', body.decode())
    assert status == 200 and len(pictures) == 7
    for picture in pictures:
        assert _get(site, picture, login=True)[1][8:12] == b"WEBP"
    assert _get(site, "/help/../viewer.py", login=True)[0] == 404


def test_tiles_of_the_map_do(site):
    base = _links(site)["Goose"]
    url = "http://dcsmaps.com/caucasus/9/310/321.png"
    assert _get(site, f"{base}/tiles/{url}") == (200, url.encode())


def test_no_data_after_leaving_srs(site, bot, monkeypatch):
    monkeypatch.setattr(share, "FRESH_S", 0.0)
    base = _links(site)["Goose"]
    bot.on_srs.remove("Goose")
    assert _get(site, base + "/api/debug")[0] == 200  # just gone: maybe a glitch
    monkeypatch.setattr(share, "GRACE_S", 0.0)
    status, body = _get(site, base + "/api/debug")
    assert status == 403 and b"Goose is not on SRS" in body
    assert _get(site, base + "/debug")[0] == 200  # the page itself tells them
    bot.on_srs.append("goose")
    monkeypatch.setattr(share, "GRACE_S", 5.0)
    assert _get(site, base + "/api/debug")[0] == 200


def test_the_bot_is_asked_once_for_many_visitors(site, bot):
    base = _links(site)["Goose"]
    for _ in range(20):
        _get(site, base + "/api/debug")
    assert len(bot.asked) <= 3


def test_a_silent_bot_is_told():
    quiet = share.DebugShare("http://127.0.0.1:1")
    status, body, _ = quiet.answer(
        quiet.path_for("Goose").replace("/debug", "/api/debug"), None)
    assert status == 503 and b"does not answer" in body
    assert quiet.links() == {"bot": False, "links": []}


def test_who_never_shakes_hands_blocks_nobody_and_a_new_certificate_is_used(tmp_path):
    server = viewer.start_viewer(Airspace.load().get("Kutaisi"), 0,
                                 debrief_dir=tmp_path / "debrief",
                                 credentials={"me": "secret"}, tls=True)
    try:
        address = server.server_address[:2]

        def certificate():
            context = ssl.create_default_context()
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
            with socket.create_connection(address, timeout=5) as raw:
                with context.wrap_socket(raw) as secure:
                    return secure.getpeercert(binary_form=True)

        silent = [socket.create_connection(address) for _ in range(5)]
        time.sleep(0.2)
        first = certificate()
        cert, key = tmp_path / ".viewer-cert.pem", tmp_path / ".viewer-key.pem"
        key.write_text("half written")
        assert certificate() == first
        assert viewer._self_signed_cert(cert, key, "new.example")
        assert certificate() != first
        for one in silent:
            one.close()
    finally:
        server.shutdown()
