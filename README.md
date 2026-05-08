# spark-game — 20 Questions on the DGX Spark

In-person terminal demo: AI thinks of a secret, you ask yes/no questions and
try to guess. Faster guess = better swag.

Beside the chat panel, the right side of the screen shows live vLLM/GPU
telemetry — KV cache, GPU memory, util, tokens/sec — so spectators see
"the AI brain working" while the player plays.

## Stack

- **Inference:** vLLM container (`vllm-spark:26.04-py3`) on `localhost:8000`
  serving `nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-NVFP4`.
- **TUI:** Python 3.12 + [Textual](https://textual.textualize.io/) + `openai`
  client (talks to vLLM over OpenAI-compatible API).
- **Telemetry:** `pynvml` for GPU stats; `httpx` + `prometheus-client` parses
  vLLM's `/metrics` endpoint.

## Layout

```
spark-game/
├── README.md (this file)
├── pyproject.toml
├── spark_game/
│   ├── app.py               Textual app entry (composes the two panels)
│   ├── game.py              State machine: INTRO → PICK_CATEGORY → COMMIT_TARGET → ASK_QUESTIONS → WIN/LOSE
│   ├── llm.py               AsyncOpenAI wrapper, streaming judge, target picker
│   ├── prompts.py           Single source of truth for system prompts and reward tier mapping
│   ├── stats.py             GpuPoller (NVML) + VllmPoller (Prometheus)
│   └── widgets/
│       ├── chat_panel.py    Left: chat transcript + input + reward banner
│       └── stats_panel.py   Right: live GPU + vLLM telemetry, sparklines
├── scripts/run.sh           Convenience launcher (sources venv + python -m spark_game.app)
└── redemptions.log          Append-only log of game outcomes (timestamp, win/lose, attempts, code, target)
```

## Running

Two independent terminal apps. Open two terminals (or split a tmux pane).

```bash
# Once: set up venv and install deps
cd ~/spark-game
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Terminal 1 — the game (where the user plays):

```bash
cd ~/spark-game && source .venv/bin/activate
spark-game        # or:  python -m spark_game.app
```

Terminal 2 — live vLLM/GPU telemetry (for spectators / demo polish):

```bash
cd ~/spark-game && source .venv/bin/activate
spark-stats       # or:  python -m spark_game.stats_app
```

Both apps poll the same vLLM `/metrics` endpoint and NVML; they don't talk
to each other. Position them side by side or game-on-laptop / stats-on-TV.

Pre-reqs:
- `~/.cache/huggingface` has the Super 120B-A12B-NVFP4 weights staged.
- vLLM container running on port 8000 with the Super model.
- `~/spark-game/redemptions.log` is the swag-table source of truth.

## Reward tiers (edit in `spark_game/prompts.py`)

| Attempts to guess | Tier label | Code prefix | Swag |
|---|---|---|---|
| 1–3 | Top tier | `TOTE-XXXX` | tote |
| 4–7 | Great | `MUG-XXXX` | mug |
| 8–15 | Solid | `HAT-XXXX` | hat |
| 16–20 | Sticker | `STICKER-XXXX` | sticker |
| Didn't guess (LOSE) | Nice try | `TRIED-XXXX` | sticker (consolation) |

The 4-char hex suffix is randomized per game so codes are unique. Staff verifies
by checking `redemptions.log`.

## Game flow

1. **INTRO** — show a 1-line welcome and 5 numbered categories.
2. Player types `1`–`5`.
3. **COMMIT_TARGET** — LLM picks one specific item in that category and commits
   it to Python state. The secret is *never* echoed back to the player during play.
4. **ASK_QUESTIONS** — each player message goes through the *judge* prompt:
   "the secret is X, classify this as a Yes/No/Sometimes/I don't know question
   or as a `Guess: yes/no` — output exactly one of those tokens."
   Tokens stream into the chat as they arrive (live token streaming gives the
   demo its "the AI is alive" feel).
5. **WIN** when judge returns `Guess: yes`. **LOSE** at 20 attempts without a win.
6. The reward banner shows the tier + code. Player shows code at the swag
   table; staff cross-references `redemptions.log`.

## Demo notes

- The first inference call after vLLM starts is **cold (~25 s)** due to Inductor
  JIT. The app pre-warms with a tiny "ping" request on launch so the first
  player doesn't wait. Subsequent calls are fast (~22–35 tok/s for the Super
  120B-A12B MoE).
- vLLM is launched with `--enforce-eager` due to a Blackwell sm_121 Triton
  topk/topp crash; ~20–30% generation slowdown. With Super's MoE that still
  feels snappy.
- `enable_thinking=False` is sent on every chat completion via
  `chat_template_kwargs` so the judge replies in 1–4 tokens (Yes / No / Guess: …)
  without burning context on chain-of-thought.
- Set `enable_thinking=True` in `llm.py` if you want to see the model's
  reasoning during `pick_target` (slower target selection but possibly more
  fair picks).

## Verification

```bash
# 1. vLLM up
curl -sS http://localhost:8000/v1/models | jq .data[0].id
# → "nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-NVFP4"

# 2. Prometheus metrics readable
curl -sS http://localhost:8000/metrics | grep vllm:gpu_cache_usage_perc

# 3. NVML works
python -c "import pynvml; pynvml.nvmlInit(); print(pynvml.nvmlDeviceGetName(pynvml.nvmlDeviceGetHandleByIndex(0)))"

# 4. Smoke test the game's own logic (no UI/LLM)
python -c "
from spark_game.game import reset, record_judge_turn, reward_tier, State
g = reset(); g.target='cat'; g.state=State.ASK_QUESTIONS
record_judge_turn(g, 'is it an animal', 'Yes')
record_judge_turn(g, 'a cat', 'Guess: yes')
assert g.state == State.WIN
print('OK', reward_tier(g).label, g.reward_code)
"
```

## Known caveats

- **TUI streams full final answer after generation completes** rather than
  token-by-token mid-stream. Yes/no answers are <12 tokens, so the user
  perceives "instant" replies after TTFT — fine for this demo. Live mid-stream
  rendering would need rich-log line replacement which Textual's `RichLog`
  doesn't expose cleanly; left as a future polish.
- **No concurrency lock** — built for one player at a time. If two terminals
  hit vLLM simultaneously, KV cache will be shared but the chat panel UX
  doesn't show "another player is in front of you."
- **Target leakage**: the secret never appears in user-visible strings, but if
  the LLM ever decides to echo it (e.g., if it ignores the system prompt), the
  chat panel will display it. Future hardening: post-process replies and replace
  the target with `[hidden]`.
