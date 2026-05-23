# vllm-spark-game

Two terminal AI games: **vLLM** runs Nemotron-Super-120B on the NVIDIA
**DGX Spark** while players try 20 Questions or Merch Negotiation, with live
GPU and vLLM telemetry beside the game.

```
vllm-spark-game  20 Questions          — AI picks a secret, you ask yes/no
spark-pitch      The Merch Negotiation  — convince an AI keeper to give you swag
spark-stats      Live telemetry panel   — runs in its own terminal, side by side
```

## Layout

```
spark_game/
├── app.py            20Q app (entry: vllm-spark-game)
├── pitch_app.py      Pitch app (entry: spark-pitch)
├── stats_app.py      Telemetry app (entry: spark-stats)
├── game.py           20Q state machine + redemption log
├── pitch_game.py     Pitch state machine
├── auto_player.py    20Q auto-asker (Ctrl-A agent-vs-agent mode)
├── pitch_player.py   Pitch auto-pitcher (Ctrl-A)
├── llm.py            Async OpenAI client wrapping vLLM (judge / hint /
│                     asker / pitch-judge / pitch-pitcher)
├── prompts.py        System prompts + per-turn formatters
├── tiers.py          RewardTier dataclass + swag-ladder thresholds
├── stats.py          Pollers: NVML (GPU), vLLM /metrics, requests.jsonl tail
├── details.py        Long-form animal/food fact paragraphs
├── content/          Target databases for 20Q
│   ├── companies.py    50 tech companies, with facts + product inventories
│   ├── animals.py      50 animals
│   └── foods.py        50 foods
└── widgets/          Textual widgets (chat panel, stats panel, etc.)
```

Three things to know:

1. **`prompts.py` is the "what the model is told" layer.** Tier definitions
   are in `tiers.py`. Target lists are in `content/`. Long-form facts are in
   `details.py`. Each concern lives in one place.
2. **The two games share `llm.py`, `tiers.py`, and the chat panel widget.**
   Otherwise they're cleanly split: `app.py` / `pitch_app.py`, `game.py` /
   `pitch_game.py`, `auto_player.py` / `pitch_player.py`.
3. **Game and telemetry run as separate processes** and communicate by
   tailing two append-only files in `~/vllm-spark-game/`: `requests.jsonl`
   (per-inference log) and `redemptions.log` (per-game outcome).

## Quick start

### Bring up vLLM

The apps default to a local OpenAI-compatible vLLM endpoint at
`http://localhost:8000/v1` and the served model name `nemotron-3-super`.

```bash
wget -O super_v3_reasoning_parser.py \
  https://huggingface.co/nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-NVFP4/raw/main/super_v3_reasoning_parser.py

docker run -d --name vllm --ipc=host --restart unless-stopped \
  --gpus all -p 8000:8000 \
  -e VLLM_NVFP4_GEMM_BACKEND=marlin \
  -e VLLM_USE_FLASHINFER_MOE_FP4=0 \
  -e VLLM_FLASHINFER_ALLREDUCE_BACKEND=trtllm \
  -e HF_TOKEN="$HF_TOKEN" \
  -v ~/.cache/huggingface:/root/.cache/huggingface \
  -v "$PWD/super_v3_reasoning_parser.py:/app/super_v3_reasoning_parser.py" \
  vllm/vllm-openai:cu130-nightly \
  vllm serve nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-NVFP4 \
    --served-model-name nemotron-3-super \
    --trust-remote-code \
    --max-model-len 32768 \
    --gpu-memory-utilization 0.85 \
    --enforce-eager \
    --max-num-seqs 4 \
    --moe-backend marlin \
    --quantization fp4 \
    --reasoning-parser-plugin /app/super_v3_reasoning_parser.py \
    --reasoning-parser super_v3 \
    --enable-auto-tool-choice \
    --tool-call-parser qwen3_coder \
    --enable-prefix-caching
```

First load takes 10–15 minutes (17 safetensor shards, ~65 GB on disk).
Verify with `curl -sS http://localhost:8000/v1/models | jq -r '.data[0].id'`;
it should print `nemotron-3-super`.

### Install + run

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e .

vllm-spark-game  # 20 Questions
spark-pitch      # Merch Negotiation
spark-stats      # Live telemetry (separate terminal)
```

If you use a different endpoint or served model name:

```bash
VLLM_BASE_URL=http://localhost:8000/v1 VLLM_MODEL=nemotron-3-super vllm-spark-game
```

## Reward tiers

Both games map outcomes to reward tiers for an in-person demo. The ladder lives
in `spark_game/tiers.py`, and every outcome appends one audit line to
`~/vllm-spark-game/redemptions.log`.

## Keys + slash commands (both games)

| Key | Action |
|---|---|
| Ctrl-N | New game |
| Ctrl-A | Toggle auto-mode (LLM plays itself) |
| Ctrl-Q | Quit |

| Command | 20Q | Pitch |
|---|---|---|
| `/hint` | vague clue, costs 2 questions | — |
| `/verdict` | — | end negotiation, take current tier |
| `/giveup` | concede → consolation sticker | concede → consolation sticker |

## Config notes

- The Docker command uses the official vLLM OpenAI server image plus
  Spark/Nemotron-specific recipe flags. Pin and retest the image tag before
  using it for a long-running demo.
- `--enforce-eager` is the predictable baseline on Blackwell `sm_121`.
  Higher-throughput settings should be validated against the exact model,
  image tag, and workload.
- `--enable-prefix-caching` is safe to leave on for repeated long prompts, but
  its effect depends on model architecture and vLLM version. The games do not
  depend on prefix-cache hits for correctness.
- Every chat completion sends `extra_body={"chat_template_kwargs":
  {"enable_thinking": False}}`. The judge needs to be fast, not
  chain-of-thought.

## Forking for a different demo

- New targets / categories: edit `spark_game/content/*.py` (one file per
  category) and `CATEGORIES` in `prompts.py`.
- Adjust difficulty or swag tiers: edit `spark_game/tiers.py`.
- Tweak the judge / pitch persona: edit the system-prompt strings in
  `spark_game/prompts.py`.

## Reward ladders

Same physical swag pool — tote, hat, sticker, water bottle — wired into both
games. Edit in `spark_game/tiers.py`.

**20 Questions**

| Questions to guess | Tier |
|---|---|
| 1–7 | tote OR water bottle (player picks) |
| 8–15 | hat |
| 16–20 | sticker |
| didn't guess / `/giveup` | consolation sticker |

**Merch Negotiation** — "keeper mood" runs 0–100; +/- after each turn.

| Mood at verdict | Tier |
|---|---|
| 100 (auto-awarded) | tote OR water bottle (player picks) |
| 66–99 | hat |
| 33–65 | sticker |
| <33 / `/giveup` | consolation sticker |

Every outcome appends one line to `~/vllm-spark-game/redemptions.log` for staff
to audit. The on-screen banner says "show this screen to claim"; there are no
claim codes.

## License

MIT — see [`LICENSE`](LICENSE).
