"""Where a GGUF model runs: CPU, GPU, or split between the two.

One place decides, for every way of running a model (in-process library or the
``llama-server`` program):

* **mode** — ``cpu`` (everything on the processor), ``gpu`` (as much as fits on the
  graphics card; any overflow spills to the CPU), ``split`` (a fixed share of the model's
  layers on the GPU and the rest on the CPU — ``percent`` 50 = half and half), or ``auto``
  (GPU if this install can use one, else CPU);
* **how many layers** that means for the actual model (read from the GGUF file itself);
* **which runtime** can do it: the in-process ``llama-cpp-python`` only offloads if it was
  built with a GPU backend (the ready-made Windows wheel is CPU-only); the separate
  ``llama-server`` has prebuilt Vulkan builds that work on AMD, NVIDIA and Intel cards.

Settings: ``[engine.adapters.native_gguf] device = "split"`` / ``gpu_percent = 50``, or the
environment (``PSYCHO_CARLA_GGUF_DEVICE``, ``PSYCHO_CARLA_GGUF_GPU_PERCENT``), or the Model
Manager / ``carla model device``. A tier can override with ``extra.device`` / ``extra.gpu_percent``.
"""

from __future__ import annotations

import os
import re
import struct
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MODES = ("auto", "cpu", "gpu", "split")
DEFAULT_PERCENT = 50
#: VRAM assumed usable when the real figure is unknown (a safe value for a 16 GB card).
ASSUMED_VRAM_GB = 12.0


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
def normalize_mode(value: Any) -> str:
    v = str(value or "").strip().lower()
    return v if v in MODES else "auto"


def clamp_percent(value: Any) -> int:
    try:
        return max(0, min(100, int(round(float(value)))))
    except (TypeError, ValueError):
        return DEFAULT_PERCENT


def settings(extra: dict[str, Any] | None = None) -> tuple[str, int]:
    """The active ``(mode, percent)``: tier override > environment > config file > auto/50."""
    extra = extra or {}
    mode = extra.get("device") or os.environ.get("PSYCHO_CARLA_GGUF_DEVICE", "")
    pct = extra.get("gpu_percent") or os.environ.get("PSYCHO_CARLA_GGUF_GPU_PERCENT", "")
    if not mode or not pct:
        try:
            from ..core.config import load_config

            cfg = load_config().engine.adapters.get("native_gguf", {}) or {}
            mode = mode or cfg.get("device", "")
            pct = pct or cfg.get("gpu_percent", "")
        except Exception:
            pass
    return normalize_mode(mode), clamp_percent(pct) if str(pct) != "" else DEFAULT_PERCENT


def save_settings(mode: str, percent: int | None = None) -> dict[str, Any]:
    """Persist the device choice to the config file."""
    if str(mode).strip().lower() not in MODES:
        return {"ok": False, "error": f"device must be one of: {', '.join(MODES)}"}
    from ..core.config import load_config, save_config

    cfg = load_config()
    table = cfg.engine.adapters.setdefault("native_gguf", {})
    table["device"] = normalize_mode(mode)
    if percent is not None:
        table["gpu_percent"] = clamp_percent(percent)
    save_config(cfg)
    m, p = settings()
    return {"ok": True, "mode": m, "percent": p,
            "message": f"models will run on: {describe(m, p)} (applies the next time a model loads)"}


def describe(mode: str, percent: int) -> str:
    return {"cpu": "the CPU only", "gpu": "the GPU (spilling to the CPU if it is too big)",
            "auto": "the GPU if available, else the CPU",
            "split": f"{percent}% GPU / {100 - percent}% CPU"}[normalize_mode(mode)]


# --------------------------------------------------------------------------- #
# Reading the model file
# --------------------------------------------------------------------------- #
_SCALARS = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "?", 10: "Q", 11: "q", 12: "d"}


def read_block_count(path: str | Path, max_bytes: int = 16 * 1024 * 1024) -> int | None:
    """Number of transformer layers, read from the GGUF metadata (``<arch>.block_count``).

    Returns ``None`` if the file is not a readable GGUF. Only the small header is read.
    """
    try:
        with open(path, "rb") as fh:
            head = fh.read(max_bytes)
    except OSError:
        return None
    if head[:4] != b"GGUF":
        return None
    pos = 4

    def take(fmt: str):
        nonlocal pos
        size = struct.calcsize(fmt)
        if pos + size > len(head):
            raise EOFError
        (val,) = struct.unpack_from("<" + fmt, head, pos)
        pos += size
        return val

    def string() -> str:
        nonlocal pos
        n = take("Q")
        if n > 1 << 24 or pos + n > len(head):
            raise EOFError
        s = head[pos:pos + n].decode("utf-8", "replace")
        pos += n
        return s

    def value(vtype: int):
        if vtype in _SCALARS:
            return take(_SCALARS[vtype])
        if vtype == 8:
            return string()
        if vtype == 9:
            inner, count = take("I"), take("Q")
            if inner in _SCALARS:
                pos_add = struct.calcsize("<" + _SCALARS[inner]) * count
                nonlocal pos
                if pos + pos_add > len(head):
                    raise EOFError
                pos += pos_add
            else:
                for _ in range(count):
                    value(inner)
            return None
        raise EOFError

    try:
        version = take("I")
        if version < 2:
            return None
        take("Q")                                   # tensor count
        kv_count = take("Q")
        arch = ""
        for _ in range(min(kv_count, 5000)):
            key = string()
            val = value(take("I"))
            if key == "general.architecture":
                arch = str(val)
            elif key.endswith(".block_count") and isinstance(val, int) and (not arch or key.startswith(arch + ".")):
                return int(val)
    except (EOFError, struct.error, UnicodeDecodeError):
        return None
    return None


# --------------------------------------------------------------------------- #
# Finding GPUs
# --------------------------------------------------------------------------- #
@dataclass
class Gpu:
    name: str
    total_gb: float = 0.0
    free_gb: float = 0.0
    backend: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "total_gb": round(self.total_gb, 1),
                "free_gb": round(self.free_gb, 1), "backend": self.backend}


_DEV_LINE = re.compile(
    r"^\s*(?P<id>[A-Za-z]+\d*)\s*:\s*(?P<name>.+?)\s*\(\s*(?P<total>[\d.]+)\s*MiB(?:\s*,\s*(?P<free>[\d.]+)\s*MiB\s*free)?\s*\)\s*$",
    re.I)


def parse_device_list(text: str) -> list[Gpu]:
    """Parse ``llama-server --list-devices`` (e.g. ``Vulkan0: AMD Radeon RX 7800 XT (16368 MiB, 15000 MiB free)``).

    CPU entries are skipped. Tolerant: an unrecognised line is ignored.
    """
    gpus = []
    for line in (text or "").splitlines():
        m = _DEV_LINE.match(line)
        if not m or m["id"].lower().startswith("cpu"):
            continue
        total = float(m["total"]) / 1024
        free = float(m["free"]) / 1024 if m["free"] else total
        gpus.append(Gpu(m["name"].strip(), total, free, re.sub(r"\d+$", "", m["id"])))
    return gpus


def _run(cmd: list[str], timeout: float = 12.0) -> str:
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                             creationflags=flags)
        return (out.stdout or "") + (out.stderr or "")
    except Exception:
        return ""


def detect_gpus(binary: Path | None = None) -> list[Gpu]:
    """GPUs this PC has, best effort: llama.cpp's own device list, else the OS's."""
    if binary is not None:
        found = parse_device_list(_run([str(binary), "--list-devices"]))
        if found:
            return found
    try:
        from ..core.telemetry import probe_vram

        _used, total_mb = probe_vram()
        if total_mb:
            return [Gpu("GPU", total_mb / 1024, total_mb / 1024, "")]
    except Exception:
        pass
    if sys.platform == "win32":
        names = _run(["powershell", "-NoProfile", "-Command",
                      "(Get-CimInstance Win32_VideoController).Name -join \"`n\""])
        return [Gpu(n.strip()) for n in names.splitlines()
                if n.strip() and "basic" not in n.lower() and "remote" not in n.lower()]
    return []


# --------------------------------------------------------------------------- #
# The plan
# --------------------------------------------------------------------------- #
@dataclass
class DevicePlan:
    mode: str                      # what will actually happen: cpu | gpu | split
    gpu_layers: int                # llama.cpp n_gpu_layers (blocks+1 = everything)
    total_layers: int
    requested: str = "auto"
    percent: int = DEFAULT_PERCENT
    note: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def gpu_share(self) -> int:
        """Percent of the model's layers that will run on the GPU."""
        if self.total_layers <= 0:
            return 0
        return min(100, round(100 * self.gpu_layers / self.total_layers))

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "requested": self.requested, "gpu_layers": self.gpu_layers,
                "total_layers": self.total_layers, "gpu_share": self.gpu_share,
                "note": self.note}


def make_plan(
    mode: str, percent: int, model_path: str | Path, *, gpu_available: bool,
    free_vram_gb: float | None = None, explicit_layers: int | None = None,
    size_gb: float | None = None,
) -> DevicePlan:
    """Decide how many layers go to the GPU for this model.

    ``explicit_layers`` (a tier's ``gpu_layers``) overrides everything; ``size_gb`` overrides
    the file's size on disk (used by tests, so they never have to create huge files).
    """
    requested = normalize_mode(mode)
    percent = clamp_percent(percent)
    path = Path(model_path)
    if size_gb is None:
        size_gb = path.stat().st_size / 1e9 if path.is_file() else 0.0
    blocks = read_block_count(path) or max(8, round(size_gb * 4)) or 32     # rough guess if unreadable
    plan = DevicePlan(mode="cpu", gpu_layers=0, total_layers=blocks, requested=requested, percent=percent)

    if explicit_layers is not None and explicit_layers >= 0:
        plan.gpu_layers = int(explicit_layers)
        plan.mode = "cpu" if explicit_layers == 0 else ("gpu" if explicit_layers > blocks else "split")
        plan.note = f"{explicit_layers} layers on the GPU (set by the tier)"
        return plan

    eff = requested
    if eff == "auto":
        eff = "gpu" if gpu_available else "cpu"
    if eff == "cpu":
        plan.note = "all layers on the CPU"
        return plan
    if not gpu_available:
        plan.note = ("GPU was requested but this install cannot use one — running on the CPU. "
                     "Install the Vulkan engine (Model Manager → Engine) or a GPU build of "
                     "llama-cpp-python.")
        return plan

    # How much VRAM can this model use? (reserve ~12% + room for the context's KV cache)
    free = free_vram_gb if free_vram_gb else ASSUMED_VRAM_GB
    usable = max(free * 0.88 - 0.6, 0.0)

    if eff == "split":
        layers = round(blocks * percent / 100)
        share_gb = size_gb * layers / blocks if blocks else 0.0
        if share_gb > usable and size_gb:
            layers = max(int(blocks * usable / size_gb), 0)
            plan.notes.append(f"the {percent}% share would not fit in about {usable:.1f} GB of VRAM — lowered")
        plan.gpu_layers = blocks + 1 if percent >= 100 and layers >= blocks else layers
        plan.mode = "split" if 0 < plan.gpu_layers <= blocks else ("gpu" if plan.gpu_layers > blocks else "cpu")
    else:                                            # gpu
        if size_gb <= usable or not size_gb:
            plan.gpu_layers, plan.mode = blocks + 1, "gpu"
        else:
            plan.gpu_layers = max(int(blocks * usable / size_gb), 0)
            plan.mode = "split" if plan.gpu_layers else "cpu"
            plan.notes.append(f"model ({size_gb:.1f} GB) is larger than the ~{usable:.1f} GB of VRAM "
                              f"available — {plan.gpu_layers} of {blocks} layers on the GPU, the rest on the CPU")
    plan.note = "; ".join([f"{plan.gpu_share}% of layers on the GPU"] + plan.notes) if plan.gpu_layers else \
        "; ".join(["all layers on the CPU"] + plan.notes)
    return plan


# --------------------------------------------------------------------------- #
# What this install can do
# --------------------------------------------------------------------------- #
def capability() -> dict[str, Any]:
    """Which runtimes could use a GPU right now."""
    from . import gguf_inprocess, llama_engine

    ok, detail = gguf_inprocess.available()
    exe = llama_engine.find_binary()
    backend = llama_engine.installed_backend(exe)
    return {
        "inprocess_available": ok,
        "inprocess_gpu": bool(ok and gguf_inprocess.gpu_offload_supported()),
        "server_installed": exe is not None,
        "server_backend": backend,
        "server_gpu": bool(exe is not None and backend in ("vulkan", "hip", "cuda", "unknown")),
        "binary": exe,
    }


def gpu_runtime_for(cap: dict[str, Any] | None = None) -> str:
    """The runtime able to use a GPU (``inprocess`` / ``server``), or ``""`` if none."""
    cap = cap or capability()
    if cap["inprocess_gpu"]:
        return "inprocess"
    if cap["server_gpu"]:
        return "server"
    return ""


def choose_runtime(runtime_setting: str = "auto", mode: str = "auto") -> str:
    """``inprocess`` or ``server`` for this device mode.

    A GPU mode prefers whichever runtime can actually use the GPU. A CPU-only in-process
    library never silently pretends to; if nothing can, the CPU-capable runtime is returned
    (and the plan's note tells the user).
    """
    setting = (runtime_setting or "auto").strip().lower()
    if setting == "auto":
        setting = os.environ.get("PSYCHO_CARLA_GGUF_RUNTIME", "auto").strip().lower() or "auto"
    if setting in ("server", "inprocess"):
        return setting
    cap = capability()
    if normalize_mode(mode) in ("gpu", "split", "auto"):
        gpu_rt = gpu_runtime_for(cap)
        if gpu_rt:
            return gpu_rt
    return "inprocess" if cap["inprocess_available"] else "server"


#: The plan used for the model that is loaded now (shown in the Model Manager).
LAST_PLAN: dict[str, Any] = {}


def start_model(
    model_path: str | Path, *, ctx: int = 4096, threads: int = 0,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Load a GGUF model with the chosen runtime and device plan. Used by chat and the Model Manager."""
    from . import gguf_inprocess, llama_engine

    extra = extra or {}
    mode, percent = settings(extra)
    runtime = choose_runtime(str(extra.get("runtime", "") or "auto"), mode)
    cap = capability()
    gpu_ok = bool(cap["inprocess_gpu"] if runtime == "inprocess" else cap["server_gpu"])
    free_vram = None
    gpus = detect_gpus(cap["binary"]) if (gpu_ok and normalize_mode(mode) != "cpu") else []
    if gpus:
        free_vram = max(g.free_gb for g in gpus)
    elif gpu_ok:
        try:
            from ..core.telemetry import probe_vram

            used, total = probe_vram()
            free_vram = (total - used) / 1024 if total else None
        except Exception:
            free_vram = None
    explicit = extra.get("gpu_layers")
    explicit = int(explicit) if isinstance(explicit, int) or (isinstance(explicit, str) and explicit.isdigit()) else None
    plan = make_plan(mode, percent, model_path, gpu_available=gpu_ok,
                     free_vram_gb=free_vram, explicit_layers=explicit)

    if runtime == "inprocess":
        llama_engine.server.stop()
        result = gguf_inprocess.engine.load(str(model_path), ctx=ctx, threads=threads,
                                            n_gpu_layers=plan.gpu_layers)
    else:
        gguf_inprocess.engine.unload()
        result = llama_engine.server.start(str(model_path), ctx=ctx, threads=threads,
                                           n_gpu_layers=plan.gpu_layers)
    result.update({"runtime": runtime, "plan": plan.to_dict(), "device_note": plan.note})
    if result.get("ok"):
        LAST_PLAN.clear()
        LAST_PLAN.update(plan.to_dict(), runtime=runtime, model_path=str(model_path))
    if result.get("ok"):
        result["message"] = f"{result.get('message', '').strip()} — {plan.note}".strip(" —")
    return result


def status() -> dict[str, Any]:
    """Everything the Model Manager shows about devices."""
    mode, percent = settings()
    cap = capability()
    binary = cap.pop("binary")
    gpus = detect_gpus(binary)
    runtime = gpu_runtime_for(cap)
    warning = ""
    if mode in ("gpu", "split") and not runtime:
        warning = ("GPU selected, but nothing installed here can use a GPU: install the Vulkan engine "
                   "(works on AMD, NVIDIA and Intel) or a GPU build of llama-cpp-python.")
    elif mode in ("gpu", "split") and not gpus:
        warning = "GPU selected, but no GPU was detected by name — it may still work if the driver is installed."
    return {"mode": mode, "percent": percent, "describe": describe(mode, percent),
            "gpus": [g.to_dict() for g in gpus], "gpu_runtime": runtime,
            **cap, "warning": warning}
