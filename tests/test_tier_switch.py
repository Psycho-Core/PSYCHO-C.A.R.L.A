"""Automatic model switching: off by default, sorts messages, never overrides the owner."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from psycho_carla.core.config import TierConfig, load_config
from psycho_carla.core.runtime import CarlaRuntime
from psycho_carla.intelligence.tier_switch import (
    CODE, DEEP, SIMPLE, TierSwitcher, classify, update_settings,
)


def _cfg(tmp_path, monkeypatch, *, code=True):
    monkeypatch.setenv("PSYCHO_CARLA_HOME", str(tmp_path))
    from psycho_carla.cli.main import main

    main(["init", "--force"])
    cfg = load_config()
    cfg.intelligence.tiers["fast_tier"] = TierConfig(provider="native_gguf", model="small.gguf")
    cfg.intelligence.tiers["deep_tier"] = TierConfig(provider="native_gguf", model="big.gguf")
    if code:
        cfg.intelligence.tiers["code_tier"] = TierConfig(provider="native_gguf", model="coder.gguf")
    return cfg


# -- classification ------------------------------------------------------------- #
@pytest.mark.parametrize("text", ["hi", "what time is it in Tokyo?", "thanks!", "tell me a joke", ""])
def test_small_talk_is_simple(text):
    assert classify(text) == SIMPLE


def test_code_questions_are_code():
    assert classify("Why does this Python function raise a KeyError?\n```\ndef f(d): return d['x']\n```") == CODE
    assert classify("write a bash script that renames every .txt file in a folder") == CODE


def test_long_or_analytical_questions_are_deep():
    assert classify("Compare and contrast these two designs and evaluate the trade-offs in depth") == DEEP
    assert classify("explain " + "this very long thing " * 80) == DEEP


# -- off by default ------------------------------------------------------------- #
def test_off_by_default(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    assert cfg.intelligence.auto_switch is False
    assert TierSwitcher(cfg).decide("debug this python traceback please, it is long enough now") is None


# -- routing -------------------------------------------------------------------- #
def test_routes_each_kind_to_its_tier(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    cfg.intelligence.auto_switch = True
    sw = TierSwitcher(cfg)
    assert sw.decide("hello there", "s1").tier == "fast_tier"
    assert sw.decide("fix this python bug: def f(): return 1/0", "s1").tier == "code_tier"
    assert sw.decide("Analyze and compare the trade-offs of both approaches in detail", "s1").tier == "deep_tier"


def test_code_falls_back_to_deep_without_a_code_tier(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch, code=False)
    cfg.intelligence.auto_switch = True
    assert TierSwitcher(cfg).decide("fix this python bug: def f(): return 1/0", "s").tier == "deep_tier"


def test_tier_without_a_model_is_skipped(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    cfg.intelligence.auto_switch = True
    cfg.intelligence.tiers["deep_tier"] = TierConfig(provider="native_gguf", model="")
    cfg.intelligence.tiers.pop("code_tier")
    sw = TierSwitcher(cfg)
    # nothing heavier is usable, so a heavy message stays on the default tier
    assert sw.decide("Analyze and compare the trade-offs of both approaches in detail", "s").tier == "fast_tier"


def test_no_ping_pong_back_to_the_light_model(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    cfg.intelligence.auto_switch = True
    cfg.intelligence.switch_back_after = 3
    sw = TierSwitcher(cfg)
    assert sw.decide("fix this python bug: def f(): return 1/0", "s").tier == "code_tier"
    assert sw.decide("thanks", "s").tier == "code_tier"        # stays: 1 simple message
    assert sw.decide("ok cool", "s").tier == "code_tier"       # stays: 2
    d = sw.decide("great", "s")                                # 3rd in a row -> back
    assert d.tier == "fast_tier" and d.switched is True


def test_sessions_do_not_affect_each_other(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    cfg.intelligence.auto_switch = True
    sw = TierSwitcher(cfg)
    sw.decide("fix this python bug: def f(): return 1/0", "a")
    assert sw.decide("hello", "b").tier == "fast_tier"


# -- runtime hook --------------------------------------------------------------- #
class _Agent:
    tier = "fast_tier"


def test_runtime_respects_a_pinned_tier(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    cfg.intelligence.auto_switch = True
    rt = CarlaRuntime(cfg)
    try:
        code = "fix this python bug: def f(): return 1/0"
        assert rt._auto_tier(code, "fast_tier", _Agent(), "s")[0] == "code_tier"
        rt.router.set_active_tier("fast_tier")                       # the owner pinned a tier
        assert rt._auto_tier(code, "fast_tier", _Agent(), "s2") == ("fast_tier", None)
    finally:
        rt.stop()


def test_runtime_respects_an_explicit_other_tier_and_pinned_agents(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    cfg.intelligence.auto_switch = True
    rt = CarlaRuntime(cfg)
    try:
        code = "fix this python bug: def f(): return 1/0"
        assert rt._auto_tier(code, "deep_tier", _Agent(), "s") == ("deep_tier", None)

        class Pinned:
            tier = "deep_tier"

        assert rt._auto_tier(code, "fast_tier", Pinned(), "s") == ("fast_tier", None)
    finally:
        rt.stop()


def test_runtime_does_nothing_when_off(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    rt = CarlaRuntime(cfg)
    try:
        assert rt._auto_tier("fix this python bug: def f(): return 1/0", "fast_tier", _Agent(), "s") == ("fast_tier", None)
    finally:
        rt.stop()


# -- settings + API ------------------------------------------------------------- #
def test_update_settings_validates_and_saves(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    assert update_settings(cfg, enabled=True)["ok"] is True
    assert load_config().intelligence.auto_switch is True
    bad = update_settings(cfg, deep_tier="nope")
    assert bad["ok"] is False and "nope" in bad["error"]
    update_settings(cfg, back_after=99)
    assert cfg.intelligence.switch_back_after == 20            # clamped


def test_api_toggle(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    from psycho_carla.server.app import create_app

    with TestClient(create_app(cfg)) as client:
        assert client.get("/api/switching").json()["enabled"] is False
        r = client.post("/api/switching", json={"enabled": True})
        assert r.status_code == 200 and r.json()["status"]["enabled"] is True
        assert client.get("/api/switching").json()["enabled"] is True
        assert client.post("/api/switching", json={"deep_tier": "nope"}).status_code == 400
