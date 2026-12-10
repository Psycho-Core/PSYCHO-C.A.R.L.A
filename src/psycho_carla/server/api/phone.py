"""Phone access settings for the HUD: switch it on, see the address, show the pairing QR code."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from .. import phone
from ..auth import is_loopback, load_api_key

router = APIRouter()


def _runtime(request: Request) -> Any:
    runtime = getattr(request.app.state, "runtime", None)
    if runtime is None:
        raise HTTPException(status_code=503, detail="Runtime not initialised.")
    return runtime


def _key_source(config: Any) -> str:
    """Where the key comes from: your own setting, or the generated pairing key."""
    env = getattr(config.server, "api_key_env", "")
    import os

    if load_api_key(getattr(config.server, "api_key", "")) or (env and os.environ.get(env, "").strip()):
        return "configured"
    return "generated"


def describe(request: Request, *, reveal: bool = True) -> dict[str, Any]:
    runtime = _runtime(request)
    cfg = runtime.config
    enabled = bool(getattr(cfg.server, "phone_access", False))
    bind = getattr(request.app.state, "bind_host", cfg.server.host)
    listening = not is_loopback(bind)                 # is the running server reachable from the network?
    port = getattr(request.app.state, "bind_port", cfg.server.port)
    auth = getattr(request.app.state, "auth", None)
    key = auth.api_key if (auth and auth.enabled) else ""
    addrs = phone.lan_addresses() if listening else []
    for a in addrs:
        a["url"] = phone.server_url(a["ip"], port)
    primary = addrs[0]["url"] if addrs else ""
    link = phone.pair_link(primary, key) if (primary and key and reveal) else ""
    return {
        "enabled": enabled,
        "listening": listening,
        "restart_needed": enabled != listening,
        "port": port,
        "addresses": addrs,
        "key_source": _key_source(cfg),
        "key": key if reveal else "",
        "pair_link": link,
        "qr_svg": phone.qr_svg(link) if link else "",
        "qr_available": bool(phone.qr_svg("x")),
    }


@router.get("/phone")
async def phone_get(request: Request):
    return describe(request)


@router.post("/phone")
async def phone_set(request: Request, body: dict[str, Any]):
    """Turn phone access on or off. It takes effect after C.A.R.L.A. restarts (the listening address changes)."""
    from ...core.config import save_config

    runtime = _runtime(request)
    enabled = bool(body.get("enabled", False))
    runtime.config.server.phone_access = enabled
    if enabled:
        phone.ensure_key(runtime.config.home)
    save_config(runtime.config)
    info = describe(request)
    info["message"] = ("Phone access is on. Restart C.A.R.L.A. so it starts listening for your phone."
                       if enabled else
                       "Phone access is off. Restart C.A.R.L.A. to stop listening on the network.")
    return info


@router.post("/phone/rotate")
async def phone_rotate(request: Request):
    """Make a new pairing key. Every paired phone has to pair again."""
    runtime = _runtime(request)
    if _key_source(runtime.config) == "configured":
        raise HTTPException(status_code=400, detail="Your key comes from your own setting "
                            "([server] api_key or PSYCHO_CARLA_API_KEY); change it there.")
    key = phone.rotate_key(runtime.config.home)
    auth = getattr(request.app.state, "auth", None)
    if auth is not None and auth.enabled:
        auth.api_key = key                            # live: old cookies stop working at once
    info = describe(request)
    info["message"] = "New key made. Pair your phone again."
    return info
