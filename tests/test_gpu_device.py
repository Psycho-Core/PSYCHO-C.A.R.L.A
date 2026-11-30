"""CPU / GPU / split selection for GGUF models."""

from __future__ import annotations

import stat
import struct
import sys
import textwrap
import types

import pytest

from psycho_carla.intelligence import gguf_device as gd
from psycho_carla.intelligence import gguf_inprocess as gi
from psycho_carla.intelligence import llama_engine as le


# -- a tiny but real GGUF file ---------------------------------------------------------------
def _s(text: str) -> bytes:
    b = text.encode()
    return struct.pack("<Q", len(b)) + b


def make_gguf(path, blocks=32, arch="qwen2", pad_mb=0, tokens=50):
    kv = []
    kv.append(_s("general.architecture") + struct.pack("<I", 8) + _s(arch))
    kv.append(_s("general.name") + struct.pack("<I", 8) + _s("Tiny"))
    # an array of strings BEFORE block_count, to prove arrays are skipped correctly
    arr = struct.pack("<I", 8) + struct.pack("<Q", 3) + _s("a") + _s("bb") + _s("ccc")
    kv.append(_s("general.tags") + struct.pack("<I", 9) + arr)
    nums = struct.pack("<I", 5) + struct.pack("<Q", 4) + struct.pack("<4i", 1, 2, 3, 4)
    kv.append(_s("general.nums") + struct.pack("<I", 9) + nums)
    kv.append(_s(f"{arch}.context_length") + struct.pack("<I", 4) + struct.pack("<I", 32768))
    kv.append(_s(f"{arch}.block_count") + struct.pack("<I", 4) + struct.pack("<I", blocks))
    toks = struct.pack("<I", 8) + struct.pack("<Q", tokens) + b"".join(_s(f"tok{i}") for i in range(tokens))
    kv.append(_s("tokenizer.ggml.tokens") + struct.pack("<I", 9) + toks)
    data = b"GGUF" + struct.pack("<I", 3) + struct.pack("<Q", 0) + struct.pack("<Q", len(kv)) + b"".join(kv)
    path.write_bytes(data + b"\0" * (pad_mb * 1024 * 1024))
    return path


def test_block_count_is_read_from_the_file(tmp_path):
    assert gd.read_block_count(make_gguf(tmp_path / "a.gguf", blocks=48)) == 48
    assert gd.read_block_count(make_gguf(tmp_path / "b.gguf", blocks=28, arch="llama")) == 28
    bad = tmp_path / "bad.gguf"
    bad.write_bytes(b"NOPE" + b"0" * 100)
    assert gd.read_block_count(bad) is None
    assert gd.read_block_count(tmp_path / "missing.gguf") is None
    trunc = tmp_path / "t.gguf"
    trunc.write_bytes((tmp_path / "a.gguf").read_bytes()[:60])
    assert gd.read_block_count(trunc) is None                      # truncated header: no crash


def test_device_list_parsing():
    text = textwrap.dedent("""\
        Available devices:
          Vulkan0: AMD Radeon RX 7800 XT (16368 MiB, 15880 MiB free)
          Vulkan1: Intel(R) UHD Graphics 770 (8000 MiB)
          CPU: 12th Gen Intel(R) Core(TM) i5-12600KF (32000 MiB, 20000 MiB free)
        garbage line
    """)
    gpus = gd.parse_device_list(text)
    assert [g.name for g in gpus] == ["AMD Radeon RX 7800 XT", "Intel(R) UHD Graphics 770"]
    assert round(gpus[0].total_gb) == 16 and round(gpus[0].free_gb, 1) == 15.5 and gpus[0].backend == "Vulkan"
    assert gd.parse_device_list("") == []


# -- the plan ---------------------------------------------------------------------------------
@pytest.fixture
def model(tmp_path):
    return make_gguf(tmp_path / "m.gguf", blocks=40, pad_mb=10)          # ~10 MB stands in for a model


def big(tmp_path, gb, blocks=64):
    """A small real GGUF header plus the size to pretend it has. (Never create a huge file in a
    test: on Windows that really writes it, and it once filled a CI runner's disk.)"""
    return make_gguf(tmp_path / f"big{gb}.gguf", blocks=blocks), gb


def test_cpu_mode_never_uses_the_gpu(model):
    p = gd.make_plan("cpu", 50, model, gpu_available=True, free_vram_gb=16)
    assert p.gpu_layers == 0 and p.mode == "cpu" and p.gpu_share == 0


def test_gpu_mode_puts_everything_on_the_gpu_when_it_fits(tmp_path):
    f, gb = big(tmp_path, 9.0)
    p = gd.make_plan("gpu", 50, f, gpu_available=True, free_vram_gb=15.5, size_gb=gb)
    assert p.mode == "gpu" and p.gpu_layers > p.total_layers == 64 and p.gpu_share == 100


def test_gpu_mode_spills_the_overflow_to_the_cpu(tmp_path):
    f, gb = big(tmp_path, 19.85)                                                                 # the 32B model
    p = gd.make_plan("gpu", 50, f, gpu_available=True, free_vram_gb=15.5, size_gb=gb)
    assert p.mode == "split" and 0 < p.gpu_layers < p.total_layers
    assert "larger than" in p.note and p.gpu_share < 100


def test_split_50_50_is_half_the_layers(model):
    p = gd.make_plan("split", 50, model, gpu_available=True, free_vram_gb=16)
    assert p.mode == "split" and p.gpu_layers == 20 and p.total_layers == 40 and p.gpu_share == 50
    assert "50% of layers on the GPU" in p.note
    assert gd.make_plan("split", 25, model, gpu_available=True, free_vram_gb=16).gpu_layers == 10
    assert gd.make_plan("split", 100, model, gpu_available=True, free_vram_gb=16).gpu_share == 100
    assert gd.make_plan("split", 0, model, gpu_available=True, free_vram_gb=16).mode == "cpu"


def test_split_is_lowered_when_the_share_does_not_fit_in_vram(tmp_path):
    f, gb = big(tmp_path, 19.85)
    p = gd.make_plan("split", 90, f, gpu_available=True, free_vram_gb=8, size_gb=gb)
    assert p.gpu_layers < round(64 * 0.9) and "lowered" in p.note


def test_gpu_requested_but_unavailable_runs_on_cpu_and_says_why(model):
    p = gd.make_plan("gpu", 50, model, gpu_available=False)
    assert p.gpu_layers == 0 and p.mode == "cpu" and "cannot use one" in p.note and "Vulkan" in p.note


def test_auto_follows_availability(model):
    assert gd.make_plan("auto", 50, model, gpu_available=True, free_vram_gb=16).mode == "gpu"
    assert gd.make_plan("auto", 50, model, gpu_available=False).mode == "cpu"
    assert "cannot use" not in gd.make_plan("auto", 50, model, gpu_available=False).note


def test_explicit_layers_override_everything(model):
    p = gd.make_plan("cpu", 50, model, gpu_available=False, explicit_layers=12)
    assert p.gpu_layers == 12 and p.mode == "split"
    assert gd.make_plan("gpu", 50, model, gpu_available=True, explicit_layers=0).mode == "cpu"


def test_unreadable_file_still_gets_a_sensible_plan(tmp_path):
    junk = tmp_path / "junk.gguf"
    junk.write_bytes(b"x" * 5000)
    p = gd.make_plan("split", 50, junk, gpu_available=True, free_vram_gb=16)
    assert p.total_layers >= 8 and 0 < p.gpu_layers < p.total_layers


# -- settings ---------------------------------------------------------------------------------
def test_settings_precedence_and_saving(tmp_path, monkeypatch):
    monkeypatch.setenv("PSYCHO_CARLA_HOME", str(tmp_path))
    for var in ("PSYCHO_CARLA_GGUF_DEVICE", "PSYCHO_CARLA_GGUF_GPU_PERCENT"):
        monkeypatch.delenv(var, raising=False)
    from psycho_carla.cli.main import main

    main(["init", "--force"])
    assert gd.settings() == ("auto", 50)
    assert gd.save_settings("split", 30)["ok"] and gd.settings() == ("split", 30)
    monkeypatch.setenv("PSYCHO_CARLA_GGUF_DEVICE", "cpu")                   # environment beats the file
    assert gd.settings() == ("cpu", 30)
    assert gd.settings({"device": "gpu", "gpu_percent": 70}) == ("gpu", 70)  # a tier beats the environment
    assert gd.save_settings("nonsense")["ok"] is False
    assert gd.clamp_percent(250) == 100 and gd.clamp_percent(-5) == 0 and gd.clamp_percent("x") == 50


# -- choosing the runtime ------------------------------------------------------------------
def cap(**kw):
    base = {"inprocess_available": True, "inprocess_gpu": False, "server_installed": False,
            "server_backend": "", "server_gpu": False, "binary": None}
    base.update(kw)
    return base


@pytest.mark.parametrize("c,mode,want", [
    (cap(), "cpu", "inprocess"),
    (cap(), "gpu", "inprocess"),                                           # nothing better; plan will warn
    (cap(inprocess_gpu=True), "gpu", "inprocess"),
    (cap(server_installed=True, server_backend="vulkan", server_gpu=True), "gpu", "server"),
    (cap(server_installed=True, server_backend="vulkan", server_gpu=True), "split", "server"),
    (cap(server_installed=True, server_backend="vulkan", server_gpu=True), "cpu", "inprocess"),
    (cap(inprocess_gpu=True, server_installed=True, server_backend="vulkan", server_gpu=True), "gpu", "inprocess"),
    (cap(inprocess_available=False), "cpu", "server"),
    (cap(server_installed=True, server_backend="cpu", server_gpu=False), "gpu", "inprocess"),
])
def test_runtime_choice_matrix(monkeypatch, c, mode, want):
    monkeypatch.delenv("PSYCHO_CARLA_GGUF_RUNTIME", raising=False)
    monkeypatch.setattr(gd, "capability", lambda: c)
    assert gd.choose_runtime("auto", mode) == want
    assert gd.choose_runtime("server", mode) == "server" and gd.choose_runtime("inprocess", mode) == "inprocess"


# -- end to end: the layer count really reaches the runtime ---------------------------------------
class FakeLlama:
    seen = {}

    def __init__(self, model_path, n_ctx=512, n_gpu_layers=0, n_threads=None, verbose=True):
        FakeLlama.seen = {"n_gpu_layers": n_gpu_layers}

    def close(self):
        pass


@pytest.fixture
def gpu_llama(monkeypatch, tmp_path):
    mod = types.ModuleType("llama_cpp")
    mod.Llama, mod.__version__ = FakeLlama, "9.9.9"
    mod.llama_supports_gpu_offload = lambda: True
    monkeypatch.setitem(sys.modules, "llama_cpp", mod)
    monkeypatch.setenv("PSYCHO_CARLA_HOME", str(tmp_path / "home"))
    for var in ("PSYCHO_CARLA_GGUF_DEVICE", "PSYCHO_CARLA_GGUF_GPU_PERCENT", "PSYCHO_CARLA_GGUF_RUNTIME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(gd, "detect_gpus", lambda b=None: [gd.Gpu("Test GPU", 16, 15, "Vulkan")])
    yield mod
    gi.engine.unload()


def test_split_50_reaches_llama_cpp_as_half_the_layers(gpu_llama, tmp_path):
    m = make_gguf(tmp_path / "m.gguf", blocks=40)
    r = gd.start_model(m, extra={"device": "split", "gpu_percent": 50})
    assert r["ok"] and r["runtime"] == "inprocess" and FakeLlama.seen["n_gpu_layers"] == 20
    assert r["plan"]["gpu_share"] == 50 and "50% of layers" in r["message"]
    assert gd.LAST_PLAN["gpu_share"] == 50
    gi.engine.unload()
    assert gd.start_model(m, extra={"device": "cpu"})["ok"] and FakeLlama.seen["n_gpu_layers"] == 0
    gi.engine.unload()
    assert gd.start_model(m, extra={"device": "gpu"})["ok"] and FakeLlama.seen["n_gpu_layers"] > 40


def test_cpu_only_library_is_not_silently_trusted_with_a_gpu_request(gpu_llama, tmp_path):
    gpu_llama.llama_supports_gpu_offload = lambda: False
    m = make_gguf(tmp_path / "m.gguf", blocks=40)
    r = gd.start_model(m, extra={"device": "gpu"})
    assert r["ok"] and FakeLlama.seen["n_gpu_layers"] == 0 and "cannot use one" in r["device_note"]


FAKE_SERVER = textwrap.dedent('''\
    #!{python}
    import sys
    from http.server import BaseHTTPRequestHandler, HTTPServer
    open({log!r}, "w").write(" ".join(sys.argv[1:]))
    port = int(sys.argv[sys.argv.index("--port") + 1])
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{{}}")
    HTTPServer(("127.0.0.1", port), H).serve_forever()
''')


@pytest.mark.skipif(sys.platform == "win32", reason="shebang script")
def test_split_reaches_llama_server_as_ngl(monkeypatch, tmp_path):
    log = tmp_path / "args.txt"
    exe = tmp_path / "vulkan-llama" / "llama-server"            # folder name marks the backend
    exe.parent.mkdir()
    exe.write_text(FAKE_SERVER.format(python=sys.executable, log=str(log)))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PSYCHO_CARLA_LLAMA_SERVER", str(exe))
    monkeypatch.setenv("PSYCHO_CARLA_HOME", str(tmp_path / "home"))
    monkeypatch.setitem(sys.modules, "llama_cpp", None)            # no in-process library at all
    monkeypatch.setattr(gd, "capability", lambda: cap(inprocess_available=False, server_installed=True,
                                                      server_backend="vulkan", server_gpu=True, binary=exe))
    monkeypatch.setattr(gd, "detect_gpus", lambda b=None: [gd.Gpu("Radeon", 16, 15, "Vulkan")])
    m = make_gguf(tmp_path / "m.gguf", blocks=40)
    try:
        r = gd.start_model(m, extra={"device": "split", "gpu_percent": 50})
        assert r["ok"] and r["runtime"] == "server", r
        assert "-ngl 20" in log.read_text()
    finally:
        le.server.stop()


def test_cpu_backend_binary_never_gets_gpu_layers():
    srv = le.LlamaServer()
    assert srv.running is False
    from pathlib import Path
    assert le.installed_backend(Path("/x/b1-cpu-/llama-server")) == "cpu"


# -- API / UI wiring ---------------------------------------------------------------------------
def test_device_api_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("PSYCHO_CARLA_HOME", str(tmp_path))
    for var in ("PSYCHO_CARLA_GGUF_DEVICE", "PSYCHO_CARLA_GGUF_GPU_PERCENT"):
        monkeypatch.delenv(var, raising=False)
    from fastapi.testclient import TestClient

    from psycho_carla.cli.main import main
    from psycho_carla.server.app import create_app

    main(["init", "--force"])
    with TestClient(create_app()) as c:
        st = c.get("/api/gguf/device").json()
        assert st["mode"] == "auto" and "gpus" in st and "gpu_runtime" in st
        r = c.post("/api/gguf/device", json={"mode": "split", "percent": 50}).json()
        assert r["ok"] and r["mode"] == "split" and r["percent"] == 50
        assert c.get("/api/gguf/device").json()["describe"] == "50% GPU / 50% CPU"
        assert c.post("/api/gguf/device", json={"mode": "gpu"}).json()["mode"] == "gpu"
        assert c.post("/api/gguf/device", json={"mode": "banana"}).status_code == 400
        warn = c.get("/api/gguf/device").json()["warning"]
        assert "GPU selected" in warn                                   # nothing here can use a GPU
    html = (__import__("pathlib").Path(__file__).parent.parent / "src/psycho_carla/server/web/templates/index.html").read_text()
    assert 'id="mmRunOn"' in html and 'id="mmGpuPercent"' in html


def test_status_describes_the_running_model_device(gpu_llama, tmp_path, monkeypatch):
    from psycho_carla.intelligence import model_manager as mm
    from psycho_carla.intelligence.model_lifecycle import ModelLifecycle

    m = make_gguf(tmp_path / "m.gguf", blocks=40)
    monkeypatch.setattr(mm, "find_gguf", lambda mid: m)
    monkeypatch.setenv("PSYCHO_CARLA_GGUF_DEVICE", "split")
    monkeypatch.setenv("PSYCHO_CARLA_GGUF_GPU_PERCENT", "50")
    lc = ModelLifecycle()
    assert lc.start("m")["ok"]
    st = lc.status()
    assert st["device"] == "50% GPU / 50% CPU" and st["gpu_layers"] == 20 and st["runtime"] == "inprocess"
    lc.stop("m")


def test_auto_pick_installs_the_vulkan_engine_for_gpu_users(tmp_path, monkeypatch):
    """Choosing GPU/split must not leave you with the CPU-only llama-server build."""
    monkeypatch.setenv("PSYCHO_CARLA_HOME", str(tmp_path))
    monkeypatch.setitem(sys.modules, "llama_cpp", None)                   # no in-process library
    monkeypatch.setenv("PSYCHO_CARLA_LLAMA_SERVER", "")
    monkeypatch.setattr(le.shutil, "which", lambda n: None)
    from fastapi.testclient import TestClient

    from psycho_carla.cli.main import main
    from psycho_carla.intelligence import model_manager as mm
    from psycho_carla.server.app import create_app

    main(["init", "--force"])
    asked = []
    monkeypatch.setattr(le, "install_engine", lambda backend="vulkan", progress=None: asked.append(backend) or {"ok": False})
    monkeypatch.setattr(mm, "pull_model", lambda *a, **k: mm.DownloadResult(False, "x", "native_onnx", message="stop here"))
    with TestClient(create_app()) as c:
        gd.save_settings("split", 50)
        c.post("/api/models/auto")
        gd.save_settings("cpu")
        c.post("/api/models/auto")
    assert asked == ["vulkan", "cpu"]
