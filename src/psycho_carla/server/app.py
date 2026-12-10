"""
PSYCHO-C.A.R.L.A. — FastAPI application.

Assembles the runtime, mounts the HUD API, the OpenAI-compatible API, the
WebSocket hub and the static holographic frontend.

Run with:  carla serve  (or: uvicorn psycho_carla.server.app:app)

Layer: Pillar 2 (Engine).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from ..core.config import CarlaConfig, load_config
from ..core.runtime import CarlaRuntime
from . import phone
from .api import channels, hud, openai_compat, phone as phone_api, upstream
from .auth import check_key, extract_key, is_loopback, resolve_auth
from .hub import WebSocketHub

WEB_DIR = Path(__file__).parent / "web"
STATIC_DIR = WEB_DIR / "static"
TEMPLATE_DIR = WEB_DIR / "templates"

# Voice samples live outside the package so they can be regenerated without
# reinstalling. Look for them next to the project root first, then under the
# runtime home.
def _voice_samples_dir(cfg_home: Path | None = None) -> Path:
    candidates = [
        Path.cwd() / "voice_samples",
        Path(__file__).resolve().parents[3] / "voice_samples",
    ]
    if cfg_home:
        candidates.append(cfg_home / "voice_samples")
    for c in candidates:
        if c.is_dir():
            return c
    return candidates[0]


def create_app(
    config: CarlaConfig | None = None,
    *,
    runtime: CarlaRuntime | None = None,
    start_runtime: bool = True,
    ensure: bool = True,
) -> FastAPI:
    """Build the C.A.R.L.A. web application."""
    if ensure and config is None and runtime is None:
        from ..core.config import ensure_config

        ensure_config()
    cfg = config or load_config()
    # The address the server is *really* bound to. It is kept apart from `cfg.server` on purpose:
    # the config object is saved back to the TOML file whenever a setting changes in the HUD, and an
    # override (a `--host` flag, or phone access) must never be written into the file.
    bind_host, bind_port = cfg.server.host, cfg.server.port
    if config is None:
        # `carla serve --host/--port` pass their overrides here, so the auth and origin
        # rules judge the address the server is *really* bound to (not the config file's).
        import os as _os

        if _os.environ.get("PSYCHO_CARLA_BIND_HOST"):
            bind_host = _os.environ["PSYCHO_CARLA_BIND_HOST"]
        if _os.environ.get("PSYCHO_CARLA_BIND_PORT", "").isdigit():
            bind_port = int(_os.environ["PSYCHO_CARLA_BIND_PORT"])

    # Phone access: listen on the local network (the key requirement below then applies).
    phone_on = bool(getattr(cfg.server, "phone_access", False))
    if phone_on and is_loopback(bind_host):
        bind_host = "0.0.0.0"

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        rt = runtime or CarlaRuntime(cfg)
        app.state.runtime = rt
        app.state.hub = WebSocketHub()
        app.state.hub.bind_loop(asyncio.get_running_loop())
        rt.hub = app.state.hub
        # Attaching the hub to the runtime is enough: `runtime.emit()` fans
        # out to it. A listener that broadcast again would deliver every
        # event to clients twice.
        if start_runtime:
            rt.start()
        # Push telemetry samples to the HUD.
        async def telemetry_pusher():
            while True:
                await asyncio.sleep(1.0)
                try:
                    summary = rt.telemetry.summary(window_minutes=15)
                    await app.state.hub.broadcast_async("telemetry", summary)
                except Exception:
                    continue

        pusher = asyncio.create_task(telemetry_pusher())
        try:
            yield
        finally:
            pusher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pusher
            if runtime is None:
                rt.stop()

    app = FastAPI(
        title="PSYCHO-C.A.R.L.A.",
        description=(
            "Personal AI on personal devices — a holographic "
            "command console for the PSYCHO-C.A.R.L.A. agent framework."
        ),
        version="1.0.0",
        lifespan=lifespan,
    )

    # -- Browser-origin safety (see server/origin.py) --------------------------- #
    from .origin import (
        LOOPBACK_ORIGIN, SAFE_METHODS, extra_origins, host_allowed, origin_allowed,
        same_origin,
    )

    loopback_bind = is_loopback(bind_host)
    extra = extra_origins(cfg.server.cors_origins, loopback_bind)
    app.state.allowed_origins = extra

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o for o in extra if o != "*"],
        allow_origin_regex=LOOPBACK_ORIGIN.pattern,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _origin_guard(request: Request, call_next):
        # A web page open in the browser must not be able to drive this server.
        if loopback_bind and not host_allowed(request.headers.get("host", "")):
            return JSONResponse({"detail": "Host not allowed"}, status_code=400)
        origin = request.headers.get("origin", "")
        if (request.method not in SAFE_METHODS and origin
                and not origin_allowed(origin, extra)
                and not same_origin(origin, request.headers.get("host", ""))):
            return JSONResponse({"detail": "Cross-site request refused"}, status_code=403)
        response = await call_next(request)
        if (request.method not in SAFE_METHODS and response.status_code < 400
                and request.url.path.startswith(("/v1/managed-agents", "/v1/agents"))):
            from .api.upstream import persist_agent_stores

            persist_agent_stores(request)       # managed + custom agents survive a restart
        return response

    # -- Authentication -------------------------------------------------------- #
    # Refuse to expose an agent (with shell + file tools) on the network
    # without a key. Loopback binds are exempt.
    import os as _os2

    api_key_cfg = getattr(cfg.server, "api_key", "")
    if phone_on:
        from .auth import load_api_key

        env_name = getattr(cfg.server, "api_key_env", "")
        explicit = load_api_key(api_key_cfg) or (_os2.environ.get(env_name, "").strip() if env_name else "")
        if not explicit:
            api_key_cfg = phone.ensure_key(cfg.home)        # the phone-pairing key
    auth = resolve_auth(
        host=bind_host,
        port=bind_port,
        api_key_env=getattr(cfg.server, "api_key_env", ""),
        api_key=api_key_cfg,
    )
    # With phone access on, requests made on this PC itself still need no key.
    auth.local_bypass = phone_on
    app.state.auth = auth
    app.state.bind_host = bind_host
    app.state.bind_port = bind_port
    app.state.phone_login_limiter = phone.LoginLimiter()

    def _authorized(headers: Any, cookies: Any, peer: str | None, query_key: str = "") -> bool:
        presented = extract_key(authorization=headers.get("authorization", ""),
                                x_api_key=headers.get("x-api-key", "")) or query_key
        if presented and check_key(presented, auth.api_key):
            return True
        if phone.token_ok(cookies.get(phone.COOKIE_NAME, ""), auth.api_key):
            return True
        return bool(auth.local_bypass and phone.is_local_request(peer, headers.get("host", ""), headers))

    if auth.enabled:
        @app.middleware("http")
        async def _auth_middleware(request: Request, call_next):
            path = request.url.path
            if path in phone.PUBLIC_PATHS:
                return await call_next(request)
            peer = request.client.host if request.client else None
            if _authorized(request.headers, request.cookies, peer):
                return await call_next(request)
            if (request.method == "GET" and path in ("/", "/m", "/voice")
                    and "text/html" in request.headers.get("accept", "")):
                return RedirectResponse("/login?next=" + path, status_code=303)
            return JSONResponse(
                {"detail": "Invalid or missing API key"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

    @app.post("/auth/login", include_in_schema=False)
    async def auth_login(request: Request):
        """Trade the pairing key for a sign-in cookie (used by the phone app and the sign-in page)."""
        who = request.client.host if request.client else "unknown"
        limiter: phone.LoginLimiter = app.state.phone_login_limiter
        if limiter.blocked(who):
            return JSONResponse({"detail": "Too many wrong keys - wait a minute."}, status_code=429,
                                headers={"Retry-After": "60"})
        try:
            body = await request.json()
        except Exception:
            body = {}
        key = str(body.get("key", "")).strip() if isinstance(body, dict) else ""
        if auth.enabled and not check_key(key, auth.api_key):
            limiter.fail(who)
            return JSONResponse({"detail": "That key is not right."}, status_code=401)
        limiter.ok(who)
        response = JSONResponse({"ok": True, "app": "PSYCHO-C.A.R.L.A."})
        if auth.enabled:
            response.set_cookie(phone.COOKIE_NAME, phone.session_token(auth.api_key),
                                max_age=phone.COOKIE_MAX_AGE, httponly=True, samesite="strict", path="/")
        return response

    @app.post("/auth/logout", include_in_schema=False)
    async def auth_logout():
        response = JSONResponse({"ok": True})
        response.delete_cookie(phone.COOKIE_NAME, path="/")
        return response

    # -- Rate limiting (security.rate_limit_enabled) --------------------------- #
    if cfg.security.rate_limit_enabled:
        from ..security.rate_limit import RateLimiter

        limiter = RateLimiter(
            rate_per_minute=cfg.security.rate_limit_rpm,
            burst=cfg.security.rate_limit_burst,
        )
        app.state.rate_limiter = limiter

        @app.middleware("http")
        async def _rate_limit_middleware(request: Request, call_next):
            client = request.client.host if request.client else "unknown"
            if not limiter.allow(client):
                return JSONResponse(
                    {"detail": "Rate limit exceeded"},
                    status_code=429,
                    headers={"Retry-After": "60"},
                )
            return await call_next(request)

    # -- API ---------------------------------------------------------------- #
    app.include_router(hud.router, prefix="/api", tags=["hud"])
    app.include_router(channels.router, prefix="/api", tags=["channels"])
    app.include_router(phone_api.router, prefix="/api", tags=["phone"])
    app.include_router(openai_compat.router, prefix=cfg.server.openai_compat_prefix,
                       tags=["openai"])
    app.include_router(upstream.router, tags=["upstream-v1"])

    # -- WebSocket ------------------------------------------------------------ #
    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        # WebSockets bypass the HTTP middleware: refuse foreign pages (cross-site
        # WebSocket hijacking) and non-loopback Host headers here.
        origin = websocket.headers.get("origin", "")
        if (not origin_allowed(origin, extra)
                and not same_origin(origin, websocket.headers.get("host", ""))) or (
                loopback_bind and not host_allowed(websocket.headers.get("host", ""))):
            await websocket.close(code=4403, reason="Origin not allowed")
            return
        # ...and the API key check, if one is configured.
        if auth.enabled:
            peer = websocket.client.host if websocket.client else None
            if not _authorized(websocket.headers, websocket.cookies, peer,
                               websocket.query_params.get("api_key", "")):
                await websocket.close(code=4401, reason="Invalid or missing API key")
                return
        hub: WebSocketHub = app.state.hub
        await hub.connect(websocket)
        rt: CarlaRuntime = app.state.runtime
        try:
            await websocket.send_json({
                "type": "snapshot",
                "ts": time.time(),
                "data": rt.status(),
            })
            while True:
                # Receive exactly one frame. Reading text and then JSON would
                # consume two frames and desynchronise the stream.
                message = await websocket.receive()
                if message.get("type") == "websocket.disconnect":
                    break
                raw = message.get("text")
                if raw is None:
                    raw = (message.get("bytes") or b"").decode("utf-8", "ignore")
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                await _handle_ws_message(app, msg, websocket)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            await hub.disconnect(websocket)

    # -- Static frontend -------------------------------------------------------- #
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # Voice samples — regenerated by tools/make_voice_samples.py.
    samples_dir = _voice_samples_dir(getattr(cfg, "home", None))
    if samples_dir.is_dir():
        app.mount(
            "/voice_samples",
            StaticFiles(directory=str(samples_dir)),
            name="voice_samples",
        )

    @app.get("/", include_in_schema=False)
    async def index():
        index_file = TEMPLATE_DIR / "index.html"
        if index_file.exists():
            return FileResponse(str(index_file))
        return JSONResponse({"error": "HUD template not found"}, status_code=500)

    @app.get("/m", include_in_schema=False)
    async def mobile_page():
        """The phone-sized chat page (what the Android app opens)."""
        page = TEMPLATE_DIR / "mobile.html"
        if page.exists():
            return FileResponse(str(page), headers={"Cache-Control": "no-store"})
        return JSONResponse({"error": "mobile template not found"}, status_code=500)

    @app.get("/login", include_in_schema=False)
    async def login_page():
        page = TEMPLATE_DIR / "login.html"
        if page.exists():
            return FileResponse(str(page), headers={"Cache-Control": "no-store"})
        return JSONResponse({"error": "login template not found"}, status_code=500)

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        fav = STATIC_DIR / "favicon.svg"
        if fav.exists():
            return FileResponse(str(fav))
        return JSONResponse({}, status_code=404)

    @app.get("/voice", include_in_schema=False)
    async def voice_audition():
        """Audition page for the TTS voices — see /voice_samples/."""
        page = TEMPLATE_DIR / "voice.html"
        if page.exists():
            return FileResponse(str(page))
        return JSONResponse({"error": "voice template not found"}, status_code=500)

    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        rt = getattr(app.state, "runtime", None)
        return {"ok": rt is not None, "app": "PSYCHO-C.A.R.L.A."}

    # -- A2A (agent-to-agent) ------------------------------------------------ #
    # Other agents call C.A.R.L.A. through the Google A2A protocol:
    # discover at /.well-known/agent.json, send tasks to /a2a/tasks.
    a2a_server = _build_a2a_server(cfg, lambda: getattr(app.state, "runtime", None), bind_host, bind_port)
    app.state.a2a = a2a_server

    @app.get("/.well-known/agent.json", include_in_schema=False)
    async def a2a_agent_card():
        return a2a_server.agent_card.to_dict()

    @app.post("/a2a/tasks", include_in_schema=False)
    async def a2a_tasks(request: Request):
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": "",
                 "error": {"code": -32700, "message": "Parse error"}},
                status_code=400,
            )
        if not isinstance(payload, dict):
            return JSONResponse(
                {"jsonrpc": "2.0", "id": "",
                 "error": {"code": -32600, "message": "Invalid Request"}},
                status_code=400,
            )
        token = extract_key(
            authorization=request.headers.get("authorization", ""),
            x_api_key=request.headers.get("x-api-key", ""),
        )
        return a2a_server.handle_request(payload, token=token or None)

    return app


def _build_a2a_server(cfg: CarlaConfig, runtime_getter: Any, bind_host: str = "", bind_port: int = 0):
    """Build the A2A server from configuration.

    ``runtime_getter`` is called at request time — the runtime is created in
    the app's lifespan, so it does not exist when the app is built.
    """
    from ..a2a import A2AServer, AgentCard

    server_cfg = getattr(cfg, "server", None)
    agent_name = str(getattr(server_cfg, "a2a_agent", "") or "")
    token = str(getattr(server_cfg, "a2a_token", "") or "")
    # Fall back to the server API key so A2A inherits the same guard.
    if not token:
        token = str(getattr(server_cfg, "api_key", "") or "")
    if not token:
        from ..server.auth import load_api_key

        token = load_api_key()

    card = AgentCard(
        name="PSYCHO-C.A.R.L.A.",
        description=(
            "Personal AI on personal devices — an agent framework with shell, "
            "file, web and memory tools running entirely on your hardware."
        ),
        url=f"http://{bind_host or getattr(server_cfg, 'host', '127.0.0.1')}:"
            f"{bind_port or getattr(server_cfg, 'port', 8787)}",
        version="1.0.0",
        capabilities=["chat", "tools", "memory", "skills"],
        skills=["orchestrator", "code_assist", "research"],
    )

    def _handler(input_text: str) -> str:
        rt = runtime_getter()
        if rt is None:
            return "PSYCHO-C.A.R.L.A. is not running."
        result = rt.ask(input_text, agent=agent_name or None)
        return str(result.get("text", "")) if isinstance(result, dict) else str(result)

    return A2AServer(card, handler=_handler, auth_token=token or None)


async def _handle_ws_message(app: FastAPI, msg: dict[str, Any],
                             websocket: WebSocket) -> None:
    """Route an inbound WebSocket message."""
    rt: CarlaRuntime = app.state.runtime
    hub: WebSocketHub = app.state.hub
    mtype = str(msg.get("type", ""))

    if mtype == "chat":
        prompt = str(msg.get("prompt", "")).strip()
        if not prompt:
            return
        agent = str(msg.get("agent", "") or "")
        tier = str(msg.get("tier", "") or "")
        session_id = str(msg.get("session_id", "default"))

        await hub.broadcast_async("chat_user", {
            "prompt": prompt, "agent": agent, "session_id": session_id,
        })
        await hub.broadcast_async("agent_status", {
            "agent": agent or rt.config.agent.default_agent, "state": "working",
        })

        # `runtime.ask` already emits an `agent_response` event, which the hub
        # fans out. Broadcasting here too would render the message twice.
        result = await asyncio.to_thread(
            rt.ask, prompt, agent=agent, tier=tier, session_id=session_id
        )
        await hub.broadcast_async("agent_status", {
            "agent": agent or rt.config.agent.default_agent, "state": "idle",
        })
        _ = result

    elif mtype == "set_tier":
        alias = str(msg.get("tier", ""))
        if rt.router.set_active_tier(alias):
            await hub.broadcast_async("tier_changed", {"tier": alias})

    elif mtype == "voice_speak":
        text = str(msg.get("text", ""))
        if rt.voice and text:
            await asyncio.to_thread(rt.voice.speak, text)

    elif mtype == "ping":
        await hub.broadcast_async("pong", {"ts": time.time()})

    elif mtype == "status":
        await websocket.send_json({"type": "snapshot", "ts": time.time(),
                                   "data": rt.status()})


app = create_app(ensure=False)   # importing this module must not write files
