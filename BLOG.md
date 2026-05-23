# vLLM on the DGX Spark: Architecture, Configuration, and Benchmarks

The DGX Spark arrived on our desk in late 2025. We pointed [vLLM](https://docs.vllm.ai/) at it,
spent a few weeks figuring out which knobs matter, and built a live in-person
demo (the `vllm-spark-game` project this blog ships alongside) to put real load on
the box. This is a write-up of what we learned: what the Spark is good at,
what it isn't, how to get vLLM running well, and what kind of throughput you
can actually expect.

The post has two parts. Part 1 (sections 1–3) is the general advice — read
this if you're spinning up your own Spark. Part 2 (sections 4–5) is a concrete
implementation walk-through using `vllm-spark-game` plus the benchmark numbers we
measured on our unit. See [README.md](README.md) for the project's day-to-day
operational docs.

---

## 1. vLLM on the DGX Spark — the short version

The DGX Spark is a 1.2 kg, 150 mm cube that NVIDIA shipped in October 2025 as a
"personal AI workstation." Inside is the **GB10 Grace Blackwell Superchip**:
a 20-core Arm CPU and a Blackwell GPU sharing **128 GB of LPDDR5X unified
memory at 273 GB/s**. NVIDIA quotes "up to 1 PFLOP at FP4 with sparsity," and
the GPU is fully programmable from CUDA, PyTorch, TensorRT, and vLLM.

The thing to understand up front is that the GPU here is **consumer-class
Blackwell (`sm_121`)**, not the datacenter Blackwell (`sm_100`) that powers
B100/B200/GB200. They are *not* binary-compatible — to quote backend.ai's
[teardown](https://www.backend.ai/blog/2026-02-is-dgx-spark-actually-a-blackwell),
"there is no kernel compatibility among the three architectures" (Hopper
`sm_90`, datacenter `sm_100`, consumer `sm_121`). Shared memory per SM, warps
per SM, and several Triton codegen assumptions differ. This shows up
everywhere when you try to run "just any vLLM build" on the Spark.

**Why vLLM is the right tool here:**

- **OpenAI-compatible HTTP API** — same `chat/completions` schema, drop-in for
  client code.
- **Continuous batching + paged KV cache** — gets reasonable throughput out of
  Spark's tight memory budget.
- **Token streaming** — feels live in a TUI demo and matters for UX.
- **Prometheus `/metrics`** — exposes `vllm:kv_cache_usage_perc`,
  `vllm:prompt_tokens_total`, `vllm:generation_tokens_total`, etc., which is
  exactly the telemetry you want when running on a constrained box.
- **NVIDIA ships an official container** (`nvcr.io/nvidia/vllm:<tag>-py3`)
  with sm_121-correct kernels and Spark-aware defaults — the easiest path
  in.

**The headline tension:** Spark has *plenty of memory* (128 GB) but
*moderate bandwidth* (273 GB/s). H100 SXM5 is roughly 3 TB/s — 10× the
bandwidth at a tenth of the unit count. M3 Ultra Mac Studios are ~819 GB/s.
Decode is fundamentally memory-bandwidth-bound, so on **dense** large
models the Spark's decode throughput is low (LMSYS measured ~2.7 tok/s
on Llama-3.1-70B FP8 at batch 1).

Where Spark *wins* is on **MoE models in NVFP4** — 100–130B total
parameters with ~10–15B active. Active params are what stream from RAM per
token, so MoE turns the bandwidth wall into a much shorter hop, and NVFP4
halves it again. Hence the model lineup NVIDIA is pushing for Spark:
[Nemotron-3-Super-120B-A12B-NVFP4](https://huggingface.co/nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-NVFP4)
(120B / 12B active) and Qwen3.5-122B-A10B-NVFP4 (122B / 10B active). Picking
the right model class is the single biggest performance lever on this
hardware.

---

## 2. DGX Spark configuration

### Hardware at a glance

| Component | Spec |
|---|---|
| SoC | NVIDIA GB10 Grace Blackwell Superchip |
| CPU | 10× Cortex-X925 + 10× Cortex-A725 (20 cores) |
| GPU | Blackwell, **48 SMs / 6,144 CUDA cores, sm_121** |
| Peak compute | 500 TFLOPS dense FP4 / 1 PFLOP sparse FP4 ("1000 TOPS") |
| Memory | **128 GB LPDDR5X, 273 GB/s, unified CPU+GPU pool** |
| GPU-visible memory | ~119.68 GB (rest reserved for system) |
| Storage | 1 TB or 4 TB self-encrypting NVMe |
| Network | 1× 10 GbE; Wi-Fi 7; **2× QSFP via ConnectX-7 "200 GbE"** |
| Power | 240 W external PSU (~140 W SoC TDP) |
| Size | 150 × 150 × 50.5 mm, 1.2 kg |
| MSRP (Founders Edition) | $4,699 (raised from $3,999 in Feb 2026) |

Sources: [NVIDIA Hardware Overview](https://docs.nvidia.com/dgx/dgx-spark/hardware.html),
[backend.ai teardown](https://www.backend.ai/blog/2026-02-is-dgx-spark-actually-a-blackwell),
[Tom's Hardware price story](https://www.tomshardware.com/desktops/mini-pcs/nvidia-dgx-spark-gets-18-percent-price-increase-as-memory-shortages-bite-founders-edition-now-usd4-699-up-from-usd3-999).

### A few quirks worth knowing

**The 200 GbE link isn't really 200 GbE.** Per
[ServeTheHome](https://www.servethehome.com/the-nvidia-gb10-connectx-7-200gbe-networking-is-really-different/),
the SoC can only supply PCIe Gen5 x4 per device, so the ConnectX-7 runs in
multi-host mode aggregating two ×4 PCIe links. NVIDIA confirmed it; the
practical reality is "2× 100 GbE, not 2× 200 GbE." If you wire two Sparks
together (the official "Spark Stacking" pattern), pin NCCL to the right
interfaces.

**Memory pressure is real.** With 128 GB unified, the GPU sees ~119 GB
because the rest is reserved for the OS, kernel page cache, and Arm CPU
processes. vLLM's default `--gpu-memory-utilization` near 1.0 will OOM the
unified pool because it doesn't know other processes need that RAM. We
recommend **0.7 explicitly** (NVIDIA's release notes do too).

**You can dual-Spark, but not many.** Two Sparks linked across the CX-7 ports
give you 256 GB unified memory across `tensor_parallel_size=2` — enough for
Llama-3.3-70B in FP8 or a constrained INT4 Llama-3.1-405B demo. Going beyond
two requires an external 200 GbE switch; there is no second port for
daisy-chaining ([forum thread](https://forums.developer.nvidia.com/t/any-plans-to-add-a-second-connect-x7-port-to-serial-stack-multiple-dgx-spark-clusters/344395)).

**NVML reports oddly on unified memory.** On a normal discrete-GPU box,
`nvidia-smi` shows GPU VRAM separately from host RAM. On Spark the pool is
shared, so `pynvml.nvmlDeviceGetMemoryInfo` sometimes returns 0/N/A — the
right fallback is `psutil.virtual_memory()`, which we use in `stats.py`.

### Where Spark is *not* the right tool

- Serious training. 273 GB/s and 140 W make even modest fine-tunes painful.
- Large *dense* models (70B+) at production latency — bandwidth-bound.
- High-concurrency serving. Spark is a single-developer or low-batch box.
- Workloads needing NVLink-class peer-to-peer between GPUs. Spark stacking
  is Ethernet, not NVLink.

---

## 3. Models and running best practices

### Use NVIDIA's container

Upstream vLLM does not currently ship aarch64 wheels with sm_121-compiled
kernels (tracking issue
[vllm/issues/36821](https://github.com/vllm-project/vllm/issues/36821)).
You can build from source with `TORCH_CUDA_ARCH_LIST=12.1a` but you will pay
in time and brittleness. The path of least pain is the
[NVIDIA-maintained container line](https://catalog.ngc.nvidia.com/orgs/nvidia/containers/vllm):

```
nvcr.io/nvidia/vllm:26.04-py3   # current latest as of writing
```

Tags follow a monthly cadence. `26.04-py3` (released 2026-04-29) ships
**vLLM 0.19.0**, CUDA 13.2.1, PyTorch 2.12.0a0; its headline is "Support
Nemotron Super V3"
([release notes](https://docs.nvidia.com/deeplearning/frameworks/vllm-release-notes/rel-26-04.html)).
Upstream is on **v0.20.2** (2026-05-10), so the container line lags upstream
by ~2 minor versions — that's normal, and worth knowing if you want a
specific upstream feature.

For this setup, we run the official `nvcr.io/nvidia/vllm:26.04-py3`
container directly and mount a host Hugging Face cache for weight reuse across
restarts.

### Startup flags that matter

These are the flags we run with and why:

```bash
vllm serve nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-NVFP4 \
  --trust-remote-code \
  --max-model-len 32768 \
  --gpu-memory-utilization 0.85 \
  --enforce-eager \
  --enable-auto-tool-choice --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3
```

- **`--enforce-eager`** — disables CUDA graph capture. CUDA graphs and
  several Triton paths still crash on sm_121 today (see the Mamba-2 Triton
  bug below). Costs 20–30% throughput; gains stability. Safe default on
  Spark until NVIDIA's container line clears the kernel issues.
- **`--gpu-memory-utilization 0.85`** — we use 0.85 because nothing else
  big is running on this Spark; NVIDIA's release notes suggest **0.7** as a
  safer floor for shared boxes (leaves headroom for the OS / container
  runtime / page cache).
- **`--max-num-seqs 4`** — NVIDIA's 26.04 notes specifically recommend this
  for Nemotron NVFP4 on Spark. Spark is not a high-concurrency box.
- **`--kv-cache-dtype fp8`** (we don't currently use it, but worth knowing) —
  cuts KV-cache memory ~2×; commonly seen in working tuned configs.
- **Reasoning / tool-call parsers** — Nemotron-3-Super uses a custom XML
  tool-call format that's byte-identical to Qwen3 Coder's. Setting both
  parsers means vLLM extracts thinking blocks and tool calls properly.

### Environment variables for NVFP4

- `VLLM_USE_FLASHINFER_MOE_FP4=1` — enables FlashInfer's NVFP4 MoE path,
  recommended for Spark NVFP4 deployments.
- `VLLM_NVFP4_GEMM_BACKEND=marlin` — Marlin is currently more reliable than
  the native CUTLASS NVFP4 GEMM on sm_121
  ([NVIDIA PSA thread](https://forums.developer.nvidia.com/t/psa-state-of-fp4-nvfp4-support-for-dgx-spark-in-vllm/353069/123)).

### Pre-stage weights

```bash
HF_TOKEN_VAL=$(grep '^export HF_TOKEN=' ~/.bashrc | tail -1 | cut -d= -f2)
docker run --rm \
  -e HF_TOKEN="$HF_TOKEN_VAL" \
  -v ~/.cache/huggingface:/root/.cache/huggingface \
  nvcr.io/nvidia/vllm:26.04-py3 \
  python -c "
from huggingface_hub import snapshot_download
snapshot_download(
  repo_id='nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-NVFP4',
  allow_patterns=['*.json','*.safetensors','*.py','*.txt','*.model'],
)
"
```

Then mount that same cache into your long-running vLLM container with
`-v ~/.cache/huggingface:/root/.cache/huggingface` and weights load from
disk on every restart — no re-download.

### Picking a model

| Model class | Fits? | Decode latency at b=1 |
|---|---|---|
| 8B dense (Llama-3.1) FP8 | trivially | ~20 tok/s (LMSYS, SGLang) |
| 20B MXFP4 MoE (GPT-OSS) | yes | ~50 tok/s (LMSYS, SGLang) |
| 70B dense FP8 | yes | ~3 tok/s — too slow for interactive |
| **100–130B MoE NVFP4 (~10–15B active)** | **yes — the sweet spot** | **9–67 tok/s depending on tuning** |
| 405B AWQ-INT4 | only across 2× Spark, with tiny `max-model-len` | demo-only |

The Spark *sweet spot* is the second-to-last row. Nemotron-3-Super-120B-A12B
and Qwen3.5-122B-A10B in NVFP4 are explicitly designed for this hardware.

### Pre-warming the JIT

First request triggers Inductor / FlashInfer JIT codegen — expect ~25 s
of dead air. Fire a tiny `ping` request from your app at startup so the
first real user doesn't wait. A one-liner is enough:

```python
await self._client.chat.completions.create(
    model=self.model,
    messages=[{"role": "user", "content": "ping"}],
    max_tokens=3, temperature=0.0,
    extra_body={"chat_template_kwargs": {"enable_thinking": False}},
)
```

---

## 4. Example implementation: `vllm-spark-game`

To stress-test all of the above on something more interesting than `curl`, we
built **vllm-spark-game** — a small Textual TUI that runs a live in-person
20 Questions round through vLLM, with a second TUI ("spark-stats") rendering
GPU and vLLM telemetry beside it for an audience watching the demo.

### What it does

The game flow:

1. **Intro** — pick a category (Tech Company / Animal / Food).
2. **Commit** — the app picks a secret from a curated database; it never
   appears on screen during play.
3. **Ask Questions** — every user message is judged by Nemotron, streamed
   token-by-token back into the chat panel.
4. **Win / Lose** — fewer questions = better reward tier. A redemption code
   is generated and logged for staff at the swag table.

The interesting wrinkle: rather than ask the LLM to recall facts from its
weights about "Apple" or "Pad Thai," we **inject a structured fact block
for the secret into the judge's prompt every turn**. The fact block has
quick boolean fields (is it vegetarian, does it have legs, public/private)
plus a 500-word long-form section. This drives accuracy on questions like
"is it gluten-free?" or "does it have legs?" — where stock LLM recall is
spotty. Source of truth: `spark_game/prompts.py` and `spark_game/details.py`.

### Architecture

```
┌───────────────────────────────┐    ┌───────────────────────────────┐
│  vllm-spark-game (TUI)        │    │  spark-stats (Textual TUI)    │
│   transcript + reward banner  │    │   GPU mem / KV cache / tok/s  │
└──────────────┬────────────────┘    └──────────────┬────────────────┘
               │ OpenAI client                      │ Prometheus / NVML
               ▼                                    ▼
        http://localhost:8000/v1            http://localhost:8000/metrics
                                                    │
        ┌───────────────────────────────────────────┴─────┐
        │  vLLM container (nvcr.io/nvidia/vllm:26.04-py3) │
        │  Nemotron-3-Super-120B-A12B-NVFP4               │
        │  --enforce-eager --max-model-len 32768          │
        └─────────────────────────────────────────────────┘
                                  │
                            GB10 GPU (sm_121)
                            128 GB unified LPDDR5X
```

The two TUIs don't talk to each other. They both poll vLLM and the GPU
independently — easy to position side-by-side or game-on-laptop /
stats-on-TV. See [README.md](README.md) for the full project layout, install
steps, and run commands.

### A few design choices worth flagging

- **Curated targets over LLM-picked targets.** The model isn't trusted to
  pick "a tech company well-known but not obvious" — fairness drift is
  real. We pick from a Python list of 49 tech companies, 50 animals,
  50 foods, each with structured facts.
- **Structured facts beat model recall.** When the judge is asked "does it
  have legs?" with `Sloth` as the secret, leaving it to the model produces
  wrong answers a frustrating fraction of the time. With a quick-facts
  block (`Legs: 4`) plus a paragraph spelling out anatomy, the judge gets
  it right consistently.
- **`enable_thinking=False`.** Nemotron's CoT scaffolding is great for
  multi-step reasoning but pure latency overhead for a 1-token "Yes" reply.
  We disable it via `chat_template_kwargs` on every chat completion.
- **Pre-warm at boot.** First call after vLLM starts takes ~25 s for
  Inductor/FlashInfer JIT. The app fires a `ping` in the background on
  launch so the first player doesn't wait.

---

## 5. Tests and results

We ran a five-scenario sweep against `nvcr.io/nvidia/vllm:26.04-py3`
container hosting `Nemotron-3-Super-120B-A12B-NVFP4` with the flags from
Section 3. Each row is the median of 3 runs after a single warm-up call.
Exact token counts come from `stream_options.include_usage` (not chunk
counts).

| Scenario | Prompt tokens | Gen tokens | TTFT | Total | Prefill tok/s | Decode tok/s |
|---|---:|---:|---:|---:|---:|---:|
| typical judge call (real 20Q) | 58 | 2 | **0.42 s** | **0.53 s** | 140 | 18† |
| medium prompt, short gen | 1,834 | 32 | 1.12 s | 4.47 s | **1,636** | 9.6 |
| long prompt, short gen | 7,234 | 32 | 3.85 s | 7.27 s | **1,877** | 9.3 |
| medium prompt, long gen | 1,834 | 108 | 1.12 s | 13.05 s | 1,639 | 9.1 |
| long prompt, long gen | 7,234 | 124 | 3.84 s | 17.64 s | 1,884 | 9.0 |

† The "typical judge" decode number is computed over only 2 tokens, so it's
noisy — read it as "the request finishes in half a second," not as a
steady-state rate.

### What the numbers mean

**Prefill scales near-linearly with prompt length.** TTFT roughly triples
when the prompt grows 4×. Prefill rate climbs from 140 → ~1,880 tok/s as
the prompt gets large enough to amortize per-request overhead. Prefill is
compute-bound and parallelizable across the whole prompt; the Blackwell
tensor cores eat this for breakfast.

**Decode is bandwidth-bound and steady at ~9 tok/s.** The number doesn't
depend on prompt length, because once the KV cache is filled, every new
token requires streaming the 12B active params through the GPU once. At
NVFP4 that's ~7.5 GB per token; at 273 GB/s the theoretical ceiling is
~36 tok/s; we hit ~25% of that.

**Why are we 25% of theoretical?** Two reasons. (1) `--enforce-eager`
disables CUDA graph capture, which on Blackwell costs 20–30% by itself.
(2) Our config is intentionally conservative — no `VLLM_USE_FLASHINFER_MOE_FP4`,
no `VLLM_NVFP4_GEMM_BACKEND=marlin`, no `--kv-cache-dtype fp8`. Community
benchmarks on the same model with tuned configs report **23 tok/s** with
Marlin + MTP speculative decoding
([NVIDIA forum](https://forums.developer.nvidia.com/t/benchmark-nvidia-nvidia-nemotron-3-super-120b-a12b-nvfp4-23-45-t-s-single-node-nvfp4/370070))
and **65 tok/s** on the smaller Nemotron-3-Nano with FlashInfer MoE FP4
([forum](https://forums.developer.nvidia.com/t/dgx-spark-nemotron3-and-nvfp4-getting-to-65-tps/355261)).

There is genuine headroom on the table; our config trades it for stability
because this box is running in a public-demo context and we'd rather have
zero crashes than 2× tok/s. Tune accordingly for your own deployment.

### Live behavior during a game

A typical 20Q turn sends ~1,000-token prompts (system prompt + facts block
+ secret + question). The end-to-end perceived latency is **~1.5 seconds**
from Enter-press to final answer rendered, of which ~0.6 s is prefill and
~0.9 s is decode of 5–15 output tokens. KV-cache utilization rarely tops 2%
during play because each game is a single short session — the headroom is
huge for a single user.

When you watch the stats TUI during a game you see the same story
visually: `prompt_tps` spikes high and brief on every Enter press, then
`gen_tps` holds steady around 9 tok/s while the answer streams.
Host memory stays parked near 95% the whole time — that's not pressure,
that's vLLM holding its reserved KV pool plus the page cache.

---

## Sources

The numbers and claims above lean on these primary sources. Anything not
cited here came from running the code on our actual unit.

- NVIDIA — [DGX Spark Hardware Overview](https://docs.nvidia.com/dgx/dgx-spark/hardware.html)
- NVIDIA — [vLLM 26.04 release notes](https://docs.nvidia.com/deeplearning/frameworks/vllm-release-notes/rel-26-04.html)
- NVIDIA — [dgx-spark-playbooks/vllm](https://github.com/NVIDIA/dgx-spark-playbooks/tree/main/nvidia/vllm)
- NVIDIA — [Nemotron-3-Super Spark Deployment Guide](https://docs.nvidia.com/nemotron/nightly/usage-cookbook/Nemotron-3-Super/SparkDeploymentGuide/README.html)
- NVIDIA Developer Forums — [State of NVFP4 support PSA](https://forums.developer.nvidia.com/t/psa-state-of-fp4-nvfp4-support-for-dgx-spark-in-vllm/353069/123)
- vLLM — [GitHub releases](https://github.com/vllm-project/vllm/releases) and [sm_121 wheel tracking issue #36821](https://github.com/vllm-project/vllm/issues/36821)
- [Hugging Face — Nemotron-3-Super-120B-A12B-NVFP4 card](https://huggingface.co/nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-NVFP4)
- [backend.ai — "Is DGX Spark actually a Blackwell?"](https://www.backend.ai/blog/2026-02-is-dgx-spark-actually-a-blackwell)
- [LMSYS — DGX Spark review](https://www.lmsys.org/blog/2025-10-13-nvidia-dgx-spark/)
- [Chips and Cheese — GB10 memory subsystem](https://chipsandcheese.com/p/inside-nvidia-gb10s-memory-subsystem)
- [ServeTheHome — GB10 ConnectX-7 networking is different](https://www.servethehome.com/the-nvidia-gb10-connectx-7-200gbe-networking-is-really-different/)
- [Simon Willison — Spark notes](https://simonwillison.net/2025/Oct/14/nvidia-dgx-spark/)
- [Tom's Hardware — Spark price increase](https://www.tomshardware.com/desktops/mini-pcs/nvidia-dgx-spark-gets-18-percent-price-increase-as-memory-shortages-bite-founders-edition-now-usd4-699-up-from-usd3-999)

---

*Written by the team at [Inferact](https://inferact.ai) on a Spark we
keep running at the office.*
