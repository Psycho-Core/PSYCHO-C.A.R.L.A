"""Phone access: pairing key, sign-in cookie, and the addresses a phone can use.

C.A.R.L.A. normally listens on this PC only (``127.0.0.1``). Turning on
``[server] phone_access`` makes it listen on the local network too, which is only
safe because a secret key is then required for every request:

* the key is generated once and kept in ``<home>/phone_key.txt`` (an explicit
  ``api_key`` / ``PSYCHO_CARLA_API_KEY`` still wins if you set one);
* the phone app trades the key for a sign-in cookie (``/auth/login``) so the
  console's pages and scripts load without a header on every request;
* requests from *this* PC (loopback peer, loopback ``Host``, no proxy headers)
  still need no key, so the desktop window keeps working.

Nothing here makes the server reachable from the internet. For use away from
home, put the PC and the phone on a private network (Tailscale or a similar VPN).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import secrets
import socket
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

COOKIE_NAME = "carla_session"
COOKIE_MAX_AGE = 60 * 60 * 24 * 365
SCHEME = "carla"

#: Paths that never need the key (the sign-in page itself, and a bare liveness probe).
PUBLIC_PATHS = ("/healthz", "/login", "/auth/login", "/auth/logout", "/docs", "/openapi.json",
                "/redoc", "/static/favicon.svg", "/favicon.ico")

_FORWARD_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded")


# --------------------------------------------------------------------------- #
# Key
# --------------------------------------------------------------------------- #
def key_path(home: str | Path) -> Path:
    return Path(home) / "phone_key.txt"


def read_key(home: str | Path) -> str:
    try:
        return key_path(home).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _write_key(home: str | Path, key: str) -> None:
    path = key_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(key + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)                      # best effort; Windows ignores most of this
    except OSError:
        pass


def new_key() -> str:
    return secrets.token_urlsafe(24)               # 192 bits


def ensure_key(home: str | Path) -> str:
    """The saved pairing key, created on first use."""
    key = read_key(home)
    if not key:
        key = new_key()
        _write_key(home, key)
    return key


def rotate_key(home: str | Path) -> str:
    key = new_key()
    _write_key(home, key)
    return key


def session_token(key: str) -> str:
    """The cookie value for a key - derived, so the key itself is never stored in the browser."""
    return hmac.new(key.encode("utf-8"), b"carla-session-v1", hashlib.sha256).hexdigest()


def token_ok(presented: str, key: str) -> bool:
    return bool(presented and key) and hmac.compare_digest(presented, session_token(key))


# --------------------------------------------------------------------------- #
# Who is at the keyboard?
# --------------------------------------------------------------------------- #
def is_local_request(peer: str | None, host_header: str, headers: Any) -> bool:
    """True for a request made on this very PC (not through a tunnel or proxy)."""
    from .origin import host_allowed

    if not peer:
        return False
    try:
        if not ipaddress.ip_address(peer.split("%")[0]).is_loopback:
            return False
    except ValueError:
        return False
    if not host_allowed(host_header):
        return False
    return not any(headers.get(h) for h in _FORWARD_HEADERS)


class LoginLimiter:
    """Five wrong keys from one address locks that address out for a minute."""

    def __init__(self, attempts: int = 5, window: float = 60.0) -> None:
        self.attempts, self.window = attempts, window
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def blocked(self, who: str) -> bool:
        now = time.monotonic()
        with self._lock:
            recent = [t for t in self._fails.get(who, []) if now - t < self.window]
            self._fails[who] = recent
            return len(recent) >= self.attempts

    def fail(self, who: str) -> None:
        with self._lock:
            self._fails.setdefault(who, []).append(time.monotonic())

    def ok(self, who: str) -> None:
        with self._lock:
            self._fails.pop(who, None)


# --------------------------------------------------------------------------- #
# Addresses and pairing link
# --------------------------------------------------------------------------- #
def _kind(ip: str) -> str:
    addr = ipaddress.ip_address(ip)
    if addr in ipaddress.ip_network("100.64.0.0/10"):
        return "tailscale"                         # Tailscale (and other CGNAT VPNs)
    if addr.is_private:
        return "home network"
    return "other"


def lan_addresses() -> list[dict[str, str]]:
    """IPv4 addresses of this PC that a phone could reach (home network, VPN)."""
    found: dict[str, str] = {}
    try:
        import psutil

        for name, addrs in psutil.net_if_addrs().items():
            for a in addrs:
                if a.family != socket.AF_INET or not a.address:
                    continue
                addr = ipaddress.ip_address(a.address)
                if addr.is_loopback or addr.is_link_local or addr.is_unspecified:
                    continue
                found[a.address] = name
    except Exception:
        pass
    if not found:                                   # psutil missing: ask the OS which way is out
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("10.255.255.255", 1))
                found[s.getsockname()[0]] = "default"
        except OSError:
            pass
    out = [{"ip": ip, "interface": name, "kind": _kind(ip)} for ip, name in found.items()]
    order = {"home network": 0, "tailscale": 1, "other": 2}
    return sorted(out, key=lambda a: (order.get(a["kind"], 3), a["ip"]))


def server_url(ip: str, port: int) -> str:
    return f"http://{ip}:{port}"


def pair_link(url: str, key: str) -> str:
    """``carla://pair?...`` - opens the phone app and fills in the address and key."""
    return f"{SCHEME}://pair?url={quote(url, safe='')}&key={quote(key, safe='')}"


def qr_svg(text: str) -> str:
    """An inline SVG QR code, or ``""`` when the optional ``segno`` package is missing."""
    try:
        import segno

        qr = segno.make(text, error="m", micro=False)
        svg = qr.svg_inline(scale=5, border=2, dark="#0b1220", light="#ffffff", omitsize=True)
        # segno writes SVG meant to sit inside an HTML page; as a stand-alone image it needs the namespace.
        return svg.replace("<svg ", '<svg xmlns="http://www.w3.org/2000/svg" ', 1) if "xmlns" not in svg else svg
    except Exception:
        return ""
