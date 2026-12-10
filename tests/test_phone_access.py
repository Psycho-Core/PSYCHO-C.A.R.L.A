"""Phone access: off by default; when on, the network needs the key and this PC does not."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from psycho_carla.core.config import load_config
from psycho_carla.server import phone
from psycho_carla.server.app import create_app


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("PSYCHO_CARLA_HOME", str(tmp_path))
    for var in ("PSYCHO_CARLA_API_KEY", "CARLA_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    from psycho_carla.cli.main import main

    main(["init", "--force"])
    return load_config()


@pytest.fixture
def phone_cfg(cfg):
    cfg.server.phone_access = True
    return cfg


def _client(cfg, **kw):
    return TestClient(create_app(cfg), **kw)


# -- off by default ------------------------------------------------------------- #
def test_off_by_default_and_loopback(cfg):
    assert cfg.server.phone_access is False
    with _client(cfg) as c:
        assert c.get("/api/status").status_code == 200           # no key needed on a loopback bind
        info = c.get("/api/phone").json()
        assert info["enabled"] is False and info["listening"] is False
        assert info["addresses"] == [] and info["key"] == ""


# -- the key is required from the network ---------------------------------------- #
def test_network_requests_need_the_key(phone_cfg):
    with _client(phone_cfg) as c:
        key = phone.read_key(phone_cfg.home)
        assert len(key) >= 24
        assert c.get("/api/status").status_code == 401
        assert c.get("/api/status", headers={"X-API-Key": "wrong"}).status_code == 401
        assert c.get("/api/status", headers={"X-API-Key": key}).status_code == 200
        assert c.get("/api/status", headers={"Authorization": f"Bearer {key}"}).status_code == 200
        assert c.get("/healthz").status_code == 200               # liveness probe stays public
        assert c.get("/login").status_code == 200


def test_server_listens_on_the_network_when_enabled(phone_cfg):
    app = create_app(phone_cfg)
    assert app.state.bind_host == "0.0.0.0"
    assert app.state.auth.enabled and app.state.auth.local_bypass


def test_html_pages_redirect_to_the_sign_in_page(phone_cfg):
    with _client(phone_cfg) as c:
        r = c.get("/m", headers={"accept": "text/html"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login")
        assert c.get("/m", headers={"accept": "application/json"}).status_code == 401


# -- signing in ------------------------------------------------------------------- #
def test_login_sets_a_cookie_that_opens_everything(phone_cfg):
    with _client(phone_cfg) as c:
        key = phone.read_key(phone_cfg.home)
        assert c.get("/api/status").status_code == 401
        r = c.post("/auth/login", json={"key": key})
        assert r.status_code == 200 and phone.COOKIE_NAME in r.headers.get("set-cookie", "")
        assert "httponly" in r.headers["set-cookie"].lower()
        assert key not in r.headers["set-cookie"]                 # the cookie is derived, not the key
        assert c.get("/api/status").status_code == 200            # cookie jar carries it
        assert c.get("/m").status_code == 200
        c.post("/auth/logout")
        assert c.get("/api/status").status_code == 401


def test_wrong_key_is_refused_and_throttled(phone_cfg):
    with _client(phone_cfg) as c:
        for _ in range(5):
            assert c.post("/auth/login", json={"key": "nope"}).status_code == 401
        key = phone.read_key(phone_cfg.home)
        assert c.post("/auth/login", json={"key": key}).status_code == 429   # locked for a minute


def test_cookie_from_another_key_is_useless(phone_cfg):
    with _client(phone_cfg) as c:
        c.cookies.set(phone.COOKIE_NAME, phone.session_token("some other key"))
        assert c.get("/api/status").status_code == 401


def test_rotating_the_key_signs_everyone_out(phone_cfg):
    with _client(phone_cfg) as c:
        old = phone.read_key(phone_cfg.home)
        c.post("/auth/login", json={"key": old})
        assert c.get("/api/status").status_code == 200
        r = c.post("/api/phone/rotate")
        assert r.status_code == 200 and r.json()["key"] != old
        assert c.get("/api/status").status_code == 401            # old cookie no longer matches
        assert c.get("/api/status", headers={"X-API-Key": r.json()["key"]}).status_code == 200


def test_your_own_key_wins_and_cannot_be_rotated(phone_cfg, monkeypatch):
    monkeypatch.setenv("PSYCHO_CARLA_API_KEY", "my-own-secret-key")
    with _client(phone_cfg) as c:
        assert c.get("/api/status", headers={"X-API-Key": "my-own-secret-key"}).status_code == 200
        info = c.get("/api/phone", headers={"X-API-Key": "my-own-secret-key"}).json()
        assert info["key_source"] == "configured"
        assert c.post("/api/phone/rotate", headers={"X-API-Key": "my-own-secret-key"}).status_code == 400


# -- this PC ----------------------------------------------------------------------- #
def test_this_pc_needs_no_key_but_a_tunnel_does(phone_cfg):
    app = create_app(phone_cfg)
    with TestClient(app, client=("127.0.0.1", 5000)) as c:
        assert c.get("/api/status").status_code == 200            # the desktop window
        # the same loopback peer behind a proxy / tunnel is NOT treated as local
        assert c.get("/api/status", headers={"X-Forwarded-For": "203.0.113.9"}).status_code == 401
        assert c.get("/api/status", headers={"Host": "carla.example.net"}).status_code == 401
    with TestClient(app, client=("192.168.1.50", 5000)) as c:
        assert c.get("/api/status").status_code == 401            # a phone on the LAN


def test_is_local_request_rules():
    assert phone.is_local_request("127.0.0.1", "127.0.0.1:8787", {}) is True
    assert phone.is_local_request("::1", "localhost:8787", {}) is True
    assert phone.is_local_request("192.168.1.9", "192.168.1.5:8787", {}) is False
    assert phone.is_local_request("127.0.0.1", "192.168.1.5:8787", {}) is False
    assert phone.is_local_request("127.0.0.1", "localhost", {"x-real-ip": "1.2.3.4"}) is False
    assert phone.is_local_request(None, "localhost", {}) is False
    assert phone.is_local_request("testclient", "localhost", {}) is False


# -- browsers on other sites still cannot drive it ----------------------------------- #
def test_cross_site_writes_stay_refused(phone_cfg):
    with _client(phone_cfg) as c:
        key = phone.read_key(phone_cfg.home)
        r = c.post("/api/switching", json={"enabled": True},
                   headers={"X-API-Key": key, "Origin": "https://evil.example"})
        assert r.status_code == 403


# -- websocket ------------------------------------------------------------------------ #
def test_websocket_needs_the_key_or_cookie(phone_cfg):
    with _client(phone_cfg) as c:
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws"):
                pass
        key = phone.read_key(phone_cfg.home)
        c.post("/auth/login", json={"key": key})
        with c.websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] in ("connected", "snapshot")


# -- the settings endpoint --------------------------------------------------------------- #
def test_turning_it_on_creates_a_key_and_asks_for_a_restart(cfg):
    with _client(cfg) as c:
        r = c.post("/api/phone", json={"enabled": True})
        assert r.status_code == 200 and r.json()["restart_needed"] is True
        assert phone.read_key(cfg.home)
        assert load_config().server.phone_access is True


def test_pairing_info_lists_addresses_and_a_link(phone_cfg, monkeypatch):
    monkeypatch.setattr(phone, "lan_addresses", lambda: [
        {"ip": "192.168.1.5", "interface": "Ethernet", "kind": "home network"},
        {"ip": "100.101.102.103", "interface": "Tailscale", "kind": "tailscale"}])
    with TestClient(create_app(phone_cfg), client=("127.0.0.1", 5000)) as c:
        info = c.get("/api/phone").json()
        assert [a["url"] for a in info["addresses"]] == ["http://192.168.1.5:8787", "http://100.101.102.103:8787"]
        assert info["pair_link"].startswith("carla://pair?url=http%3A%2F%2F192.168.1.5%3A8787&key=")
        assert info["key"] in info["pair_link"]
        assert info["restart_needed"] is False and info["listening"] is True
        if info["qr_available"]:
            assert info["qr_svg"].lstrip().startswith("<svg")


def test_qr_is_a_standalone_svg_image():
    pytest.importorskip("segno")
    svg = phone.qr_svg("carla://pair?url=http%3A%2F%2F192.168.1.5%3A8787&key=abc")
    assert svg.startswith("<svg") and 'xmlns="http://www.w3.org/2000/svg"' in svg     # renders inside <img src="data:...">


def test_address_kinds():
    assert phone._kind("192.168.0.4") == "home network"
    assert phone._kind("10.0.0.2") == "home network"
    assert phone._kind("100.88.1.1") == "tailscale"
    assert phone._kind("8.8.8.8") == "other"


def test_key_file_is_stable_until_rotated(tmp_path):
    first = phone.ensure_key(tmp_path)
    assert phone.ensure_key(tmp_path) == first
    assert phone.rotate_key(tmp_path) != first
    assert phone.session_token("a") != phone.session_token("b")
