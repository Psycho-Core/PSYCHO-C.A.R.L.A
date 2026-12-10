"""Bugs found by the full-code sweep (2026-12-10); each test failed before the fix."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from psycho_carla.core.config import CarlaConfig, TierConfig, load_config, save_config


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PSYCHO_CARLA_HOME", str(tmp_path))
    for var in ("PSYCHO_CARLA_API_KEY", "CARLA_API_KEY", "PSYCHO_CARLA_BIND_HOST", "PSYCHO_CARLA_BIND_PORT"):
        monkeypatch.delenv(var, raising=False)
    from psycho_carla.cli.main import main

    main(["init", "--force"])
    return tmp_path


def _saved_host(home) -> str:
    text = (home / "psycho_carla.toml").read_text(encoding="utf-8")
    return re.search(r'^host\s*=\s*"([^"]*)"', text[text.index("[server]"):], re.M).group(1)


def test_phone_access_never_rewrites_the_saved_host(home):
    """Saving any setting while phone access was on used to write host = "0.0.0.0" into the file,
    after which turning phone access off made the server refuse to start (exposed, no key)."""
    from psycho_carla.server.app import create_app

    cfg = load_config()
    cfg.server.phone_access = True
    save_config(cfg)
    app = create_app(load_config())
    assert app.state.bind_host == "0.0.0.0"
    with TestClient(app, client=("127.0.0.1", 5000)) as c:
        assert c.post("/api/safe-mode", json={"enabled": True}).status_code == 200   # saves the config
        assert c.post("/api/phone", json={"enabled": False}).status_code == 200
    assert _saved_host(home) == "127.0.0.1"
    app2 = create_app(load_config())                      # phone access now off: must still start, on loopback
    assert app2.state.bind_host == "127.0.0.1" and not app2.state.auth.enabled


def test_a_serve_flag_override_is_not_saved_either(home, monkeypatch):
    from psycho_carla.server.app import create_app

    monkeypatch.setenv("PSYCHO_CARLA_BIND_HOST", "0.0.0.0")
    monkeypatch.setenv("PSYCHO_CARLA_BIND_PORT", "9911")
    monkeypatch.setenv("PSYCHO_CARLA_API_KEY", "a-long-enough-secret-key")
    app = create_app()
    assert (app.state.bind_host, app.state.bind_port) == ("0.0.0.0", 9911)
    with TestClient(app, headers={"X-API-Key": "a-long-enough-secret-key"}) as c:
        assert c.post("/api/safe-mode", json={"enabled": True}).status_code == 200
    assert _saved_host(home) == "127.0.0.1"
    assert "9911" not in (home / "psycho_carla.toml").read_text(encoding="utf-8")


def test_phone_panel_reports_the_port_really_in_use(home, monkeypatch):
    from psycho_carla.server.app import create_app

    monkeypatch.setenv("PSYCHO_CARLA_BIND_PORT", "9922")
    cfg = load_config()
    cfg.server.phone_access = True
    save_config(cfg)
    with TestClient(create_app(), client=("127.0.0.1", 5000)) as c:
        assert c.get("/api/phone").json()["port"] == 9922


def test_listing_models_tolerates_adapters_that_return_names(home):
    """gemma.cpp and the cloud chain list plain strings; router.list_models() crashed on them."""
    from psycho_carla.providers.router import ModelRouter

    cfg = CarlaConfig()
    cfg.intelligence.default_tier = "fast_tier"
    cfg.intelligence.tiers = {"fast_tier": TierConfig(provider="gemma_cpp", model="g",
                                                      extra={"model_path": "/x/gemma-2b.sbs"})}
    models = ModelRouter(cfg).list_models()
    assert models == [{"id": "gemma-2b", "tier": "fast_tier"}]
