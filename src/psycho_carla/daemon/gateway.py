"""
GatewayDaemon — owns the runtime, scheduler and HTTP server as one unit.

The daemon is what makes `carla daemon start` different from
`carla serve`: it supervises the process, restarts on failure, and
shuts everything down in the right order.

It also defines the **session key** scheme, which is how a conversation is
identified across channels: the same person on the HUD and on the CLI
resolves to the same session key when their channel ids are linked.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from ..core.config import CarlaConfig, load_config


class GatewayDaemon:
    """Composes the runtime, scheduler and server into a supervised daemon."""

    def __init__(
        self,
        config: CarlaConfig | None = None,
        *,
        runtime: Any = None,
    ) -> None:
        self.config = config or load_config()
        self._runtime = runtime
        self._server: Any = None
        self._running = False
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._started_at = 0.0

    # -- session keys -------------------------------------------------------- #
    @staticmethod
    def session_key(
        platform: str,
        chat_type: str,
        chat_id: str,
        thread_id: str | None = None,
    ) -> str:
        """The canonical session key for a conversation.

        The shape is stable across channels: ``agent:main:<platform>:
        <chat_type>:<chat_id>:<thread_id>``.
        """
        return f"agent:main:{platform}:{chat_type}:{chat_id}:{thread_id}"

    # -- lifecycle ----------------------------------------------------------- #
    @property
    def running(self) -> bool:
        return self._running

    @property
    def uptime(self) -> float:
        return time.time() - self._started_at if self._started_at else 0.0

    @property
    def runtime(self) -> Any:
        return self._runtime

    def start(self, *, background: bool = False) -> None:
        """Start the daemon.

        With ``background=True`` the console is launched as a detached
        child process. Otherwise the daemon runs in the foreground and
        blocks until stopped.
        """
        with self._lock:
            if self._running:
                return
            self._running = True
            self._started_at = time.time()
            self._stop_event.clear()

        if background:
            self._spawn_background()
            return

        self._run_foreground()

    def _spawn_background(self) -> None:
        """Launch the console as a detached child process."""
        from .service import console_command

        cmd = console_command()
        log_dir = Path(self.config.home) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        out = open(log_dir / "console.log", "ab")
        err = open(log_dir / "console.err.log", "ab")
        env = dict(os.environ)
        env.setdefault("PSYCHO_CARLA_HOME", str(self.config.home))
        detach: dict[str, Any] = {}
        if sys.platform == "win32":
            # start_new_session is POSIX-only; these flags detach from the console.
            detach["creationflags"] = (
                getattr(subprocess, "DETACHED_PROCESS", 0x8)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        else:
            detach["start_new_session"] = True
        try:
            subprocess.Popen(  # noqa: S603 - the command is ours, not user input
                cmd,
                stdout=out,
                stderr=err,
                stdin=subprocess.DEVNULL,
                env=env,
                **detach,
            )
        except Exception:
            self._running = False
            raise
        finally:
            out.close()
            err.close()

    def _run_foreground(self) -> None:
        """Run the console in the foreground until interrupted."""
        from ..core.runtime import CarlaRuntime
        from ..server.app import create_app

        rt = self._runtime or CarlaRuntime(self.config)
        self._runtime = rt
        rt.start()

        import uvicorn

        server_cfg = self.config.server
        pid_file = pid_path(self.config)
        write_pid_file(pid_file)
        try:
            app = create_app(self.config, runtime=rt)
            uvicorn.run(
                app,
                host=getattr(app.state, "bind_host", server_cfg.host),   # 0.0.0.0 when phone access is on
                port=getattr(app.state, "bind_port", server_cfg.port),
                log_level=self.config.log_level.lower(),
            )
        finally:
            pid_file.unlink(missing_ok=True)

    def stop(self) -> None:
        """Stop the daemon and release its resources."""
        with self._lock:
            if not self._running:
                return
            self._running = False
        self._stop_event.set()
        if self._runtime is not None:
            try:
                self._runtime.stop()
            except Exception:
                pass

    def request_stop(self, *_: Any) -> None:
        """Signal handler entry point."""
        self.stop()
        sys.exit(0)

    def install_signal_handlers(self) -> None:
        """Stop cleanly on SIGINT/SIGTERM."""
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, self.request_stop)
            except (ValueError, OSError):
                # Not on the main thread — nothing to do.
                pass

    # -- status ---------------------------------------------------------------- #
    def status(self) -> dict[str, Any]:
        """A status report for `carla daemon status`."""
        report: dict[str, Any] = {
            "running": self._running,
            "uptime_seconds": round(self.uptime, 1),
            "home": str(self.config.home),
            "pid": os.getpid(),
        }
        if self._runtime is not None:
            try:
                report["runtime"] = self._runtime.status()
            except Exception:
                pass
        return report


def write_pid_file(path: str | Path) -> Path:
    """Write the current PID to a file."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(os.getpid()), encoding="utf-8")
    return p


def read_pid_file(path: str | Path) -> int:
    """Read a PID from a file, or 0 when it is absent or unreadable."""
    p = Path(path)
    try:
        return int(p.read_text(encoding="utf-8").strip())
    except Exception:
        return 0


def is_process_alive(pid: int) -> bool:
    """Is a PID still running?

    Never uses ``os.kill(pid, 0)``: on Windows that call *terminates* the process.
    """
    if pid <= 0:
        return False
    try:
        import psutil

        return psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


def pid_path(config: Any) -> Path:
    """Where the background daemon records its process id."""
    return Path(config.home) / "daemon.pid"


def daemon_state(config: Any) -> dict[str, Any]:
    """What the *separately running* daemon is doing (read from its pid file and port)."""
    pid = read_pid_file(pid_path(config))
    alive = is_process_alive(pid)
    state: dict[str, Any] = {"running": alive, "pid": pid if alive else 0,
                             "home": str(config.home),
                             "address": f"{config.server.host}:{config.server.port}"}
    if pid and not alive:
        state["stale_pid_file"] = True
    if alive:
        try:
            import psutil

            state["uptime_seconds"] = round(time.time() - psutil.Process(pid).create_time(), 1)
        except Exception:
            pass
    return state


def stop_daemon(config: Any, timeout: float = 15.0) -> dict[str, Any]:
    """Stop the background daemon: ask politely, then force. Safe if it is not running."""
    path = pid_path(config)
    pid = read_pid_file(path)
    if not is_process_alive(pid):
        path.unlink(missing_ok=True)
        return {"ok": True, "was_running": False, "message": "the daemon is not running"}
    try:
        import psutil

        proc = psutil.Process(pid)
        for child in proc.children(recursive=True):       # e.g. a llama-server it started
            child.terminate()
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except psutil.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    except Exception as exc:
        return {"ok": False, "was_running": True, "message": f"could not stop pid {pid}: {exc}"}
    path.unlink(missing_ok=True)
    return {"ok": True, "was_running": True, "message": f"stopped the daemon (pid {pid})"}


__all__ = [
    "GatewayDaemon",
    "daemon_state",
    "pid_path",
    "stop_daemon",
    "is_process_alive",
    "read_pid_file",
    "write_pid_file",
]
