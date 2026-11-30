"""Scheduler tools — let an agent set up recurring tasks, and manage them.

``schedule_task`` / ``list_scheduled_tasks`` / ``pause_scheduled_task`` /
``resume_scheduled_task`` / ``cancel_scheduled_task`` sit on top of the same
persistent scheduler as ``cron_add`` and the HUD's Cron panel. A scheduled
task runs an agent with a prompt on a cron schedule.

``knowledge_sql`` runs read-only SQL over the synced knowledge store, for the
counting / ranking / filtering questions keyword search cannot answer.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from ..registry import ToolRegistry, get_registry

_MAX_ROWS = 50


def _runtime():
    from ...core.state import get_runtime

    return get_runtime()


def _need(tool: str) -> str:
    return f"Error: {tool} needs a running C.A.R.L.A. runtime (use `carla serve`)."


def schedule_task(name: str, schedule: str, prompt: str, agent: str = "orchestrator") -> str:
    """Schedule a recurring task: run ``prompt`` with ``agent`` on a cron ``schedule``."""
    rt = _runtime()
    if rt is None:
        return _need("schedule_task")
    if not (name or "").strip() or not (prompt or "").strip():
        return "Error: a name and a prompt are required."
    try:
        job = rt.add_job(name.strip(), schedule.strip(), agent=agent or "orchestrator",
                         prompt=prompt, speak=False)
    except ValueError as exc:
        return f"Error: bad cron schedule ({exc}). Use 5 fields, e.g. '0 9 * * 1-5' for 9am on weekdays."
    return f"Scheduled '{job.name}' ({job.schedule}) as {job.id}."


def list_scheduled_tasks() -> str:
    """List every scheduled task with its schedule and last result."""
    rt = _runtime()
    if rt is None:
        return _need("list_scheduled_tasks")
    jobs = rt.list_jobs()
    if not jobs:
        return "No scheduled tasks."
    return "\n".join(
        f"{j['id']}  {'paused' if not j['enabled'] else 'active'}  {j['schedule']}  "
        f"{j['name']}  (agent {j['agent']}, ran {j['run_count']}x, last: {j['last_status'] or 'never'})"
        for j in jobs)


def _set_enabled(job_id: str, enabled: bool, tool: str) -> str:
    rt = _runtime()
    if rt is None:
        return _need(tool)
    if not rt.scheduler.update(job_id.strip(), enabled=enabled):
        return f"Error: no scheduled task {job_id!r}."
    return f"Task {job_id} {'resumed' if enabled else 'paused'}."


def pause_scheduled_task(task_id: str) -> str:
    """Pause a scheduled task (it keeps its schedule and can be resumed)."""
    return _set_enabled(task_id, False, "pause_scheduled_task")


def resume_scheduled_task(task_id: str) -> str:
    """Resume a paused scheduled task."""
    return _set_enabled(task_id, True, "resume_scheduled_task")


def cancel_scheduled_task(task_id: str) -> str:
    """Delete a scheduled task for good."""
    rt = _runtime()
    if rt is None:
        return _need("cancel_scheduled_task")
    return (f"Cancelled {task_id}." if rt.remove_job(task_id.strip())
            else f"Error: no scheduled task {task_id!r}.")


# --------------------------------------------------------------------------- #
# knowledge_sql
# --------------------------------------------------------------------------- #
_WRITE_WORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|create|replace|attach|detach|pragma|vacuum|reindex)\b", re.I)
_LITERALS = re.compile(r"'(?:[^']|'')*'")

SCHEMA = (
    "documents(doc_id, source, title, body, url, created_at, updated_at, metadata); "
    "document_terms(doc_id, term, count)"
)


def knowledge_sql(query: str, limit: int = _MAX_ROWS) -> str:
    """Run a read-only SQL SELECT over the knowledge store (counts, rankings, filters).

    Tables: documents(doc_id, source, title, body, url, created_at, updated_at, metadata).
    """
    rt = _runtime()
    if rt is None or getattr(rt, "knowledge", None) is None:
        return "Error: the knowledge store is not available (no running runtime)."
    text = (query or "").strip().rstrip(";").strip()
    if not re.match(r"(?is)^(select|with)\b", text):
        return "Error: only SELECT queries are allowed."
    if ";" in _LITERALS.sub("''", text):
        return "Error: one statement at a time."
    if _WRITE_WORDS.search(_LITERALS.sub("''", text)):
        return "Error: this tool is read-only."
    path = getattr(rt.knowledge, "_db_path", None) or rt.config.data_dir / "knowledge.db"
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            conn.set_authorizer(_read_only_authorizer)
            cur = conn.execute(text)
            cols = [d[0] for d in cur.description or []]
            rows = cur.fetchmany(max(1, min(int(limit), 500)))
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        return f"Error: query failed: {exc}. Schema: {SCHEMA}"
    if not rows:
        return "(no rows)"
    out = [" | ".join(cols)] + [" | ".join("" if v is None else str(v)[:200] for v in r) for r in rows]
    return "\n".join(out)


def _read_only_authorizer(action, arg1, arg2, db_name, source):
    """SQLite-level guard: allow only reading — whatever the SQL text looks like."""
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
               sqlite3.SQLITE_RECURSIVE}
    return sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY


def _s(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or []}


def register(reg: ToolRegistry | None = None) -> None:
    reg = reg or get_registry()
    reg.register("schedule_task", schedule_task, "Schedule a recurring task: an agent runs a prompt on a cron schedule.",
                 _s({"name": {"type": "string"}, "schedule": {"type": "string", "description": "5-field cron, e.g. '0 9 * * 1-5'"},
                     "prompt": {"type": "string"}, "agent": {"type": "string"}}, ["name", "schedule", "prompt"]),
                 namespace="scheduler")
    reg.register("list_scheduled_tasks", list_scheduled_tasks, "List scheduled tasks.", _s({}), namespace="scheduler")
    reg.register("pause_scheduled_task", pause_scheduled_task, "Pause a scheduled task.",
                 _s({"task_id": {"type": "string"}}, ["task_id"]), namespace="scheduler")
    reg.register("resume_scheduled_task", resume_scheduled_task, "Resume a paused scheduled task.",
                 _s({"task_id": {"type": "string"}}, ["task_id"]), namespace="scheduler")
    reg.register("cancel_scheduled_task", cancel_scheduled_task, "Delete a scheduled task.",
                 _s({"task_id": {"type": "string"}}, ["task_id"]), namespace="scheduler")
    reg.register("knowledge_sql", knowledge_sql,
                 "Read-only SQL over the synced knowledge store (documents table) for counts, rankings and filters.",
                 _s({"query": {"type": "string"}, "limit": {"type": "integer"}}, ["query"]), namespace="knowledge")


register()
