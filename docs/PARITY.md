# C.A.R.L.A. vs OpenJarvis — what matches, what doesn't

*Audited 2026-11-30 against **OpenJarvis 1.0.4** (the published PyPI wheel, read as data and
never executed). The older audits in `docs/audits/` compared against an earlier release and claimed
"complete"; that is no longer true — OpenJarvis grew, and the first pass missed things.*

"Jarvis" here means OpenJarvis (the project this one was modelled on). This is **feature**
parity, not code parity: C.A.R.L.A. is original code and shares none of it.

## Method
1. Static inventory of the upstream wheel (`ast` over every module): registered agents, tools,
   channels, connectors, engines, memory/speech/learning/compression registries, CLI commands,
   server routes, config dataclasses.
2. The same inventory taken from C.A.R.L.A. at runtime, then diffed.
3. Every gap judged: build it, or record why not.
4. Functional smoke over C.A.R.L.A.: every HTTP route, every tool, every agent, every CLI
   command, every channel and connector was actually exercised (see `tests/`).

## Result

| Area | OpenJarvis 1.0.4 | C.A.R.L.A. | Status |
|---|---|---|---|
| Agents | 23 | 26 (all 23 + 3) | ✅ complete |
| Channels | 30 | 49 ids (all 30) | ✅ complete |
| Knowledge connectors | 27 | 28 (all 27) | ✅ complete |
| Model engines | 7 registered (+ OpenAI-compatible family) | 23 adapters | ✅ complete (+ in-process GGUF, OpenRouter) |
| Tools | 65 names | 102 (all 65 after this audit) | ✅ **7 were missing**: `schedule_task`, `list/pause/resume/cancel_scheduled_task`, `knowledge_sql`, `mcp_adapter`* — now built |
| CLI | 40 top-level commands | 53 | ✅ missing `start/stop/restart`, `gateway`, `host`, `self-update` — now built |
| HTTP API | 88 routes | 177 | ✅ missing managed-agent task/learning/trace detail and tool credentials — now built |
| Memory backends | bm25, dense, hybrid, sqlite, faiss, colbert, knowledge-graph | hybrid (embeddings + keyword), **BM25 keyword (new)**, semantic, knowledge-graph tools | 🟡 no FAISS / ColBERT (heavy optional deps) |
| Persistence | scheduler, managed agents survive restart | **were lost on restart — fixed** | ✅ |

\* `mcp_adapter` is OpenJarvis's wrapper that surfaces MCP-server tools as tools; C.A.R.L.A.'s MCP
client registers connected servers' tools directly (`docs/MCP.md`), so the capability exists, under a
different mechanism.

## Not built — deliberately or not yet

| Upstream feature | Why it is not here |
|---|---|
| Learning algorithms **GRPO, SFT trainers, ACE, DSPy, GEPA** (+ spec search) | ML training pipelines needing torch and GPUs. C.A.R.L.A. has trace-driven optimisers for prompts, routing and tool choice, and `tools/finetune_lora.py` for LoRA fine-tuning on your own chats — not wired into the learning loop. **A real gap.** |
| Compression strategies (model-summarisation, tiered summaries, session consolidation, rule-based) | C.A.R.L.A. has one session-compression routine (`sessions/compression.py`). **A real gap.** |
| Cloud speech/TTS engines (Deepgram, OpenAI Whisper/TTS, Cartesia) | Excluded on purpose: the owner's rule is local CPU-only voice. |
| Pearl crypto-mining integration (`pearl` CLI, miners) | Out of scope: unrelated to a personal assistant. (A small `mine` stub exists.) |
| Sendblue iMessage helpers (`verify`, `register-webhook`, `test`) | Niche paid service; the channel itself exists. |
| Skill index auto-sync / auto-discovery, digest sections, apple-only connectors on Windows | Not built / not applicable to Windows. |
| FAISS and ColBERT memory backends | Optional heavy dependencies; hybrid + BM25 cover typical memory sizes. |

## Where C.A.R.L.A. goes beyond it
In-process GGUF models (3B–32B, no server), OpenRouter, safe mode with an Approvals panel, origin /
SSRF hardening for the local server, backup/restore, first-run wizard, a Windows exe built by CI,
a real-download engine check, and a documented security model.

## Settings
OpenJarvis has 75 config dataclasses (441 fields); C.A.R.L.A. has 37 tables. The difference is mostly
structure (it keeps one generic table for all engines and channels instead of one class each).
Real setting gaps follow the missing features above (learning algorithms, speech cloud engines,
skill sources).
