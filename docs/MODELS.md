# Models, GPU and memory

C.A.R.L.A. never bundles a model. You point a **tier** (`fast_tier`,
`deep_tier`, …) at a provider; the Model Manager (HUD → **Models**, or
`carla model …`) fetches and controls models.

## Engines

| Engine | Where it runs | Notes |
|---|---|---|
| **`native_gguf`** (default) | C.A.R.L.A. downloads llama.cpp and runs it for you, hidden | GGUF models 3B–32B; CPU, Vulkan GPU or HIP |
| `native_onnx` | inside C.A.R.L.A. (CPU, optional DirectML GPU) | tiny models only (≤1.5B) |
| OpenRouter | cloud | free and paid hosted models; `carla model cloud MODEL --ask-key` |
| Remote | another PC on your network | `carla model remote HOST MODEL` |
| Ollama / LM Studio / vLLM | separate app you run | optional; not needed |

### How GGUF models run (no Ollama, no separate program)

`native_gguf` loads the model **inside C.A.R.L.A.'s own process** with
`llama-cpp-python` — nothing else runs. Start loads it into RAM, Stop / Free memory
unloads it. Verified on Windows: model loaded in-process, no child processes,
answered a question, memory released.

- **Windows exe:** the release build bundles the CPU build of the library.
- **From source:** `pip install llama-cpp-python --prefer-binary --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu`
- **GPU:** see *CPU, GPU or both* below.
- If llama-cpp-python is missing, C.A.R.L.A. automatically falls back to the separate program:

### The separate llama-server fallback

```powershell
carla engine install --backend vulkan   # any GPU: AMD RX 7800 XT, NVIDIA, Intel
carla engine install --backend cpu      # the OptiPlex (no GPU)
carla model local ; carla model pull gguf:qwen2.5-coder-14b-uncensored --engine native_gguf
```

Or do it all in the HUD: **Models → Install engine → Download → Use this → Start**.
Start launches `llama-server` on `127.0.0.1` (never exposed); Stop / Free
memory shuts it down. GPU layers are chosen from model size (a 32B model on a
16 GB card is split between GPU and RAM — slower but it runs).

### Catalog (GGUF)

| Model | Size | For |
|---|---|---|
| Qwen2.5-Coder 1.5B / 3B | 1.1 / 2.1 GB | OptiPlex (8 GB RAM) — official, not uncensored |
| **Llama 3.2 3B abliterated** | 2.2 GB | OptiPlex — uncensored chat |
| Qwen2.5-Coder 7B | 4.7 GB | tight on 8 GB; fine on the main PC |
| Qwen2.5-Coder 14B (official / **abliterated**) | 9 GB | 16 GB GPU fits fully |
| **Qwen2.5-Coder 32B abliterated** | 19.9 GB | 16 GB GPU + 32 GB RAM, partial offload |

All seven repos and files were confirmed to exist on 2026-11-25 (sizes match;
run the *Engine check* workflow to re-verify), and the 1.5B model was
downloaded and answered a question on a real Windows machine through the
built-in engine. The 14B and 32B models were confirmed to exist but have not been
run by us. If a file ever disappears, use **Custom model** with the new name. "Abliterated" = refusals removed by editing the weights;
check each model's licence and card.

**Ajax (PewDiePie):** a Qwen3.5-9B fine-tune. As of the last reports there
were no public weights. When a Hugging Face GGUF exists, add it with
**Custom model** (repo + `.gguf` file). It is too big for the OptiPlex anyway.

## Controls (HUD Model Manager and CLI)

- **Download / Delete** — catalog models, or **Custom model**: an Ollama tag
  (`name:tag`) or a Hugging Face repo `owner/name` (+ optional file:
  `.gguf` for llama.cpp, `.onnx` for native). `carla model custom REF --engine …`.
- **Start / Stop** (native) — loads / unloads the model. Chat and the manager
  share one loaded copy, so Stop really frees the RAM.
- **Free memory** — unloads every native model and asks a running Ollama to
  evict its models. `carla model free`.
- **Auto-pick** — largest built-in model that fits free RAM
  (needs ~2.6x the model file size). `carla model auto`.
- **Use another PC** — `carla model remote 192.168.1.50 qwen3:8b [--kind openai]`.

## GPU (native engine, Windows)

The native engine uses **DirectML**, which works on AMD Radeon (e.g. RX 7800 XT),
NVIDIA and Intel GPUs.

```powershell
pip uninstall onnxruntime
pip install -e ".[native-gpu]"      # installs onnxruntime-directml
carla model device gpu              # or the "device" menu in the Model Manager
```

`carla model device` shows what is installed. If the GPU session fails to
start, the engine falls back to CPU and says so. Default is `cpu`
(the path tested here). **GPU mode is implemented and unit-tested for provider
selection, but has not been run on real GPU hardware** — report any issue.
For 7B+ models on a GPU, Ollama or LM Studio are the better-trodden route.

## Choosing a model for weak hardware

Rule of thumb for Q4 models: file size ≈ 0.55 GB per billion parameters; keep
2 GB of RAM free for the OS. An 8 GB machine → about 3B parameters at most.

## Uncensored models

The catalog lists only mainstream models. For community "abliterated" /
"uncensored" models, use **Custom model** with the Ollama tag or Hugging Face
repo — and check each model's licence yourself.

## Your conversations as training data

`carla export --format training -o data.jsonl` writes chat-format JSONL from
your stored sessions (user/assistant turns only). Fine-tuning itself is not
built in; this is the dataset step.

## CPU, GPU or both

Pick where models run in the Model Manager (**Run on**), or from the command line:

```powershell
carla model device                       # show: what it's set to, GPUs found, what can use them
carla model device cpu                   # everything on the processor
carla model device gpu                   # as much as fits on the graphics card; overflow goes to the CPU
carla model device split --percent 50    # half the model's layers on the GPU, half on the CPU
carla model device auto                  # GPU if this install can use one, else CPU (default)
```

- **Split** puts that share of the model's *layers* on the GPU (read from the GGUF file, e.g. 40
  layers at 50% = 20 on the GPU). Use it when a model is too big for your VRAM, or to leave VRAM
  free for something else. A share that wouldn't fit is lowered automatically and the Model
  Manager says so.
- **GPU** mode is "as much as fits": a 9 GB model on a 16 GB card runs fully on the GPU; the 32B
  model (19.9 GB) automatically becomes a split with the rest on the CPU.
- The choice is saved in `[engine.adapters.native_gguf] device / gpu_percent`, can be overridden by
  the environment (`PSYCHO_CARLA_GGUF_DEVICE`, `PSYCHO_CARLA_GGUF_GPU_PERCENT`) and per tier
  (`extra.device`, `extra.gpu_percent`, or an exact `extra.gpu_layers`). It applies the next time a
  model loads (changing it unloads the current model).

**What can use the GPU** — one of:
1. the **GPU release** (`PsychoCARLA-windows-x64-gpu.zip`): the in-app engine compiled for **Vulkan**
   (AMD, NVIDIA and Intel; no CUDA/ROCm needed);
2. **Install engine → Vulkan** in the Model Manager (llama.cpp's own prebuilt Vulkan `llama-server`,
   run as a separate hidden process);
3. from source: `pip install` the `-vulkan.whl` from the release page.

The normal release's engine is CPU-only. If you select GPU and nothing installed can use one, C.A.R.L.A.
runs on the CPU and says so (it never silently pretends). **Status:** the layer planning, the settings,
the runtime selection and the passing of the layer count to llama.cpp are unit-tested; the Vulkan builds
are compiled and start-checked by GitHub Actions, but **no one has run them on a real graphics card yet**
(the build machines have none) — your RX 7800 XT run is the first real test. Needs an up-to-date driver.

## Automatic model switching

**Off by default.** Turn it on in the Model Manager (*Switch models automatically*), the phone menu,
`carla model switching on`, or `auto_switch = true` under `[intelligence]`.

Each new message is sorted by plain keyword and length rules (no model is asked, so it is free and
predictable) and sent to a tier:

| Kind of message | Tier (setting) | Falls back to |
|---|---|---|
| quick chat | `switch_simple_tier` (`fast_tier`) | the default tier |
| code (code blocks, errors, "write a script", languages) | `switch_code_tier` (`code_tier`) | `deep_tier` |
| hard questions (long, "compare", "analyze", "step by step") | `switch_deep_tier` (`deep_tier`) | the default tier |

- A tier with **no model chosen** is skipped, so with only one model installed nothing changes.
- **Your choice wins:** a tier you pin in *Capability Tiers*, a tier named in the request, or an agent
  fixed to a tier is never overridden.
- **Only one local model is in memory at a time**, so switching between two *local* models reloads
  the model (seconds to a minute for a big one). Moving *up* is immediate; moving back to the light
  model waits for `switch_back_after` (default 3) easy messages in a row, to avoid reloading back and
  forth. It is most useful when one tier is local and the other is a cloud (OpenRouter) or
  other-PC model.
- Each answer shows which tier replied, and a note appears when it switched.

The sorting is a heuristic: it will sometimes pick the lighter or heavier model than you would. Pin
a tier to override it.

