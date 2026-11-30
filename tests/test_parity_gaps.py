"""Features OpenJarvis 1.0.4 has that C.A.R.L.A. was missing, plus the bugs found closing them."""

from __future__ import annotations

import json
import subprocess
import sys
import time

import pytest

from psycho_carla.core.config import load_config
from psycho_carla.core.runtime import CarlaRuntime
from psycho_carla.core.state import clear_runtime, set_runtime


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("PSYCHO_CARLA_HOME", str(tmp_path))
    from psycho_carla.cli.main import main

    main(["init", "--force"])
    runtime = CarlaRuntime(load_config())
    set_runtime(runtime)
    yield runtime
    clear_runtime()
    runtime.stop()


def run(rt, _tool, **args):
    return rt.tools.execute(_tool, args, approved=True).content


# -- scheduler: persistence (jobs used to vanish on every restart) -------------------
def test_scheduled_jobs_survive_a_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("PSYCHO_CARLA_HOME", str(tmp_path))
    from psycho_carla.cli.main import main

    main(["init", "--force"])
    a = CarlaRuntime(load_config())
    a.add_job("daily", "0 9 * * 1-5", "morning_digest", "brief me")
    a.stop()
    b = CarlaRuntime(load_config())
    jobs = b.list_jobs()
    assert [j["name"] for j in jobs] == ["daily"] and jobs[0]["prompt"] == "brief me"
    b.stop()


def test_corrupt_job_file_is_set_aside_not_fatal(tmp_path):
    from psycho_carla.agents.scheduler import Scheduler

    f = tmp_path / "scheduler.json"
    f.write_text("{ this is not json")
    s = Scheduler(store_path=f)
    assert s.list_jobs() == [] and (tmp_path / "scheduler.corrupt").exists()
    s.add("x", "* * * * *")
    assert json.loads(f.read_text())["jobs"][0]["name"] == "x"


def test_save_is_atomic_and_remove_persists(tmp_path):
    from psycho_carla.agents.scheduler import Scheduler

    f = tmp_path / "s.json"
    s = Scheduler(store_path=f)
    job = s.add("x", "* * * * *")
    assert not f.with_suffix(".tmp").exists()
    s.remove(job.id)
    assert Scheduler(store_path=f).list_jobs() == []


# -- scheduler tools ------------------------------------------------------------------------
def test_schedule_task_tools_round_trip(rt):
    assert "Scheduled 'daily'" in run(rt, "schedule_task", name="daily", schedule="0 9 * * 1-5",
                                      prompt="hi", agent="morning_digest")
    assert "bad cron" in run(rt, "schedule_task", name="x", schedule="nope", prompt="hi")
    assert "Error" in run(rt, "schedule_task", name="", schedule="* * * * *", prompt="")
    job_id = rt.list_jobs()[0]["id"]
    assert "paused" in run(rt, "pause_scheduled_task", task_id=job_id)
    assert "paused" in run(rt, "list_scheduled_tasks")
    assert "resumed" in run(rt, "resume_scheduled_task", task_id=job_id)
    assert "Cancelled" in run(rt, "cancel_scheduled_task", task_id=job_id)
    assert "No scheduled tasks" in run(rt, "list_scheduled_tasks")
    assert "Error" in run(rt, "pause_scheduled_task", task_id="nope")


def test_creating_a_recurring_task_needs_approval_in_safe_mode(rt):
    res = rt.tools.execute("schedule_task", {"name": "n", "schedule": "* * * * *", "prompt": "p"})
    assert res.ok is False and "approval" in res.error and rt.list_jobs() == []


# -- knowledge_sql ----------------------------------------------------------------------------
def test_knowledge_sql_reads_but_never_writes(rt):
    rt.knowledge._conn.execute(
        "INSERT INTO documents(doc_id, source, title, body) VALUES ('d1','notes','T','body')")
    rt.knowledge._conn.commit()
    out = run(rt, "knowledge_sql", query="SELECT source, COUNT(*) n FROM documents GROUP BY source")
    assert "notes | 1" in out
    for bad in ("DROP TABLE documents", "SELECT 1; DROP TABLE documents",
                "WITH x AS (SELECT 1) DELETE FROM documents", "UPDATE documents SET title='x'",
                "SELECT load_extension('x')", "PRAGMA writable_schema=1"):
        assert run(rt, "knowledge_sql", query=bad).startswith("Error"), bad
    assert "notes | 1" in run(rt, "knowledge_sql", query="SELECT source, COUNT(*) FROM documents GROUP BY 1")
    # a literal that merely contains a write word is fine
    assert run(rt, "knowledge_sql", query="SELECT title FROM documents WHERE body LIKE '%delete%'") == "(no rows)"


# -- memory: BM25 keyword mode --------------------------------------------------------------
def test_memory_keyword_mode_ranks_exact_words(rt):
    for text in ("the tungsten alloy melts at a very high temperature",
                 "grandma's apple pie recipe uses cinnamon", "tungsten tungsten tungsten drill bit notes"):
        rt.memory_store(text)
    hits = rt.memory.search("tungsten", top_k=3, mode="keyword")
    assert hits and "tungsten" in hits[0].content and all("pie" not in h.content for h in hits)
    assert hits[0].score == 1.0
    assert rt.memory.search("zzzzqqq", mode="keyword") == []
    assert rt.memory.search("tungsten", mode="semantic") and rt.memory.search("tungsten")
    assert "tungsten" in run(rt, "memory_search", query="tungsten", mode="keyword")


# -- daemon: pid handling, Windows-safe ---------------------------------------------------
def test_is_process_alive_does_not_signal_the_process():
    from psycho_carla.daemon.gateway import is_process_alive

    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert is_process_alive(p.pid) and p.poll() is None        # os.kill(pid, 0) kills it on Windows
        assert not is_process_alive(0) and not is_process_alive(-5) and not is_process_alive(2**30)
    finally:
        p.kill()


def test_stop_daemon_kills_it_and_its_children_and_cleans_up(tmp_path):
    from psycho_carla.core.config import CarlaConfig
    from psycho_carla.daemon.gateway import daemon_state, pid_path, stop_daemon

    cfg = CarlaConfig()
    cfg.home = tmp_path
    child = ("import subprocess,sys,time;"
             "subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);time.sleep(60)")
    p = subprocess.Popen([sys.executable, "-c", child])
    time.sleep(0.8)
    pid_path(cfg).write_text(str(p.pid))
    assert daemon_state(cfg)["running"]
    r = stop_daemon(cfg, timeout=10)
    assert r["ok"] and r["was_running"]
    p.wait(timeout=10)
    assert not pid_path(cfg).exists() and not daemon_state(cfg)["running"]
    assert stop_daemon(cfg)["was_running"] is False                # idempotent


def test_stale_pid_file_is_reported_and_cleaned(tmp_path):
    from psycho_carla.core.config import CarlaConfig
    from psycho_carla.daemon.gateway import daemon_state, pid_path, stop_daemon

    cfg = CarlaConfig()
    cfg.home = tmp_path
    pid_path(cfg).write_text("999999")
    assert daemon_state(cfg)["stale_pid_file"] is True
    assert stop_daemon(cfg)["ok"] and not pid_path(cfg).exists()


def test_background_command_works_for_the_frozen_exe(monkeypatch):
    from psycho_carla.daemon import service

    assert service.console_command()[-3:] == ["-m", "psycho_carla", "serve"]
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert service.console_command() == [sys.executable, "--no-window"]   # not `-m`, which the exe lacks


def test_gateway_and_aliases_are_wired():
    from psycho_carla.cli.main import build_parser

    p = build_parser()
    for argv, want in ((["gateway", "stop"], "stop"), (["start"], "start"), (["restart"], "restart"),
                       (["stop"], "stop")):
        assert p.parse_args(argv).gateway_cmd == want
    assert p.parse_args(["daemon", "stop"]).daemon_cmd == "stop"
    assert p.parse_args(["host", "gguf:qwen2.5-coder-1.5b"]).tier == "fast_tier"
    assert p.parse_args(["self-update", "--apply"]).apply is True


# -- serve --host: the auth/origin rules must judge the real bind address ---------------
def test_serve_host_override_reaches_the_app(tmp_path, monkeypatch):
    monkeypatch.setenv("PSYCHO_CARLA_HOME", str(tmp_path))
    from psycho_carla.cli.main import main
    from psycho_carla.server.app import create_app

    main(["init", "--force"])
    monkeypatch.setenv("PSYCHO_CARLA_BIND_HOST", "0.0.0.0")      # what `carla serve --host 0.0.0.0` sets
    monkeypatch.delenv("PSYCHO_CARLA_API_KEY", raising=False)
    with pytest.raises(Exception):                                 # no API key on a public bind -> refuses
        create_app()


def test_self_update_check(monkeypatch, capsys):
    import httpx

    from psycho_carla.cli.main import main

    class R:
        def json(self):
            return [{"tag_name": "v9.9.9", "published_at": "2030-01-01T00:00:00Z",
                     "html_url": "https://example.test/rel", "draft": False}]

    monkeypatch.setattr(httpx, "get", lambda *a, **k: R())
    main(["self-update"])
    out = capsys.readouterr().out
    assert "v9.9.9" in out and "installed" in out


# -- managed agents survive a restart; the routes OpenJarvis has that we lacked ---------------
def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("PSYCHO_CARLA_HOME", str(tmp_path))
    from fastapi.testclient import TestClient

    from psycho_carla.cli.main import main
    from psycho_carla.server.app import create_app

    main(["init", "--force"])
    return TestClient(create_app())


def test_managed_and_custom_agents_persist_across_restart(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        aid = c.post("/v1/managed-agents", json={"name": "Researcher", "agent": "deep_research"}).json()["id"]
        c.post(f"/v1/managed-agents/{aid}/tasks", json={"prompt": "weekly summary"})
    with _client(tmp_path, monkeypatch) as c2:                     # a fresh server process
        got = c2.get(f"/v1/managed-agents/{aid}").json()
        assert got["name"] == "Researcher" and got["tasks"][0]["prompt"] == "weekly summary"
        task_id = got["tasks"][0]["id"]
        assert c2.get(f"/v1/managed-agents/{aid}/tasks/{task_id}").json()["prompt"] == "weekly summary"
        assert c2.get(f"/v1/managed-agents/{aid}/tasks/nope").status_code == 404
        assert "advice" in c2.get(f"/v1/managed-agents/{aid}/learning").json()
        assert c2.get(f"/v1/managed-agents/{aid}/traces/987654").status_code == 404
        c2.delete(f"/v1/managed-agents/{aid}")
    with _client(tmp_path, monkeypatch) as c3:
        assert c3.get(f"/v1/managed-agents/{aid}").status_code == 404   # the delete persisted too


def test_tool_credentials_use_the_vault_and_never_echo_values(tmp_path, monkeypatch):
    monkeypatch.delenv("PSYCHO_CARLA_VAULT_KEY", raising=False)
    with _client(tmp_path, monkeypatch) as c:
        r = c.post("/v1/tools/web_search/credentials", json={"credentials": {"API_KEY": "sk-SECRET-123"}})
        assert r.status_code == 200 and "SECRET" not in r.text
        st = c.get("/v1/tools/web_search/credentials/status")
        assert st.json() == {"tool": "web_search", "configured": True, "keys": ["API_KEY"]} and "SECRET" not in st.text
        assert c.get("/v1/tools/other/credentials/status").json()["configured"] is False
        assert c.delete("/v1/tools/web_search/credentials/API_KEY").json()["deleted"] is True
        assert c.get("/v1/tools/web_search/credentials/status").json()["configured"] is False
        assert c.post("/v1/tools/web_search/credentials", json={"credentials": {}}).status_code == 400
        assert c.post("/v1/tools/bad name!/credentials", json={"credentials": {"A": "b"}}).status_code in (400, 404, 422)
    assert "SECRET" not in "".join(p.read_text(errors="ignore") for p in tmp_path.rglob("*.toml"))
