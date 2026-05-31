# vllm-spark-game companion notes

This repository is the demo workload linked from the vLLM DGX Spark article. The
canonical article lives in the vLLM blog; this file keeps the public repo from
carrying stale benchmark prose or outdated setup guidance.

## Current serving target

- Hardware: NVIDIA DGX Spark / GB10 with the `sm_121` target and one 128 GB
  unified CPU/GPU memory pool.
- Runtime: vLLM's official OpenAI-compatible server image. At the time of the
  demo, the tested compatibility track was `vllm/vllm-openai:cu130-nightly`;
  pin the exact release tag, commit-specific nightly tag, or image digest for a
  reproducible deployment.
- Model: `nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-NVFP4`.
- Served model name: `nemotron-3-super`.
- Key local-serving flags: `--max-model-len 131072`,
  `--gpu-memory-utilization 0.85`, `--max-num-seqs 4`,
  `--reasoning-parser nemotron_v3`, `--enable-auto-tool-choice`, and
  `--tool-call-parser qwen3_coder`.

See [README.md](README.md) for the exact Docker command and game launch steps.

## What this demo exercises

`vllm-spark-game` runs two terminal games against a local vLLM endpoint:

- `vllm-spark-game`: a 20 Questions game where Nemotron judges each question
  against a hidden target.
- `spark-pitch`: a merch-negotiation game where the player tries to persuade an
  AI keeper.
- `spark-stats`: a sidecar telemetry TUI that polls vLLM `/metrics`, request
  logs, and local system/GPU counters.

The point is to exercise the same serving path described in the article:
OpenAI-compatible chat requests, streaming responses, prompt prefill, decode,
KV-cache behavior, and live telemetry on one DGX Spark.

## Evaluation framing

Keep performance claims in this repo narrow. The blog now frames the numbers as
an application-oriented single-Spark evaluation, not a leaderboard submission or
a universal DGX Spark ceiling.

The current Nemotron-3-Super eval in the article uses five scenarios and reports
a measured decode range of 22.7-23.7 tok/s for that exact model, image, and
runtime configuration. The real 20Q judge call is a noisy 2-token generation, so
its user-facing latency matters more than its per-token decode rate.

For model-selection guidance, avoid stale per-model token/s tables in this repo.
The article treats 100-130B MoE NVFP4 models with roughly 10-15B active
parameters as the high-capacity local-serving fit for Spark, while noting that
optimized recipes can report up to 67 tok/s depending on the model and runtime.

## Maintenance checklist

When the vLLM DGX Spark article changes, keep these repo surfaces aligned:

- `README.md`: Docker command, model name, served model name, setup notes.
- `pyproject.toml`: package description.
- `spark_game/stats.py`: `MAX_MODEL_LEN` and telemetry comments.
- This file: high-level serving target and eval framing.
