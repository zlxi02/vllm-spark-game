"""High-frequency probe of vLLM's KV-cache metrics.

Polls /metrics every 100 ms while you fire a request from another terminal,
then prints a timestamped table so we can see the actual peak shape of
`vllm:kv_cache_usage_perc` across the request's lifetime.  Lets us tell
whether "always 6 blocks" is a polling artifact (we miss the prefill
spike) or what vLLM is genuinely reporting.

Usage:
    # Terminal A (start the probe; runs ~30s by default):
    python scripts/kv_probe.py

    # Terminal B (during the probe window, fire a real request):
    curl -sS http://localhost:8000/v1/chat/completions \
        -H 'Content-Type: application/json' \
        -d '{"model":"nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-NVFP4",
             "messages":[{"role":"user","content":"Write a 250-word story."}],
             "max_tokens":400}' > /dev/null
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

# Allow running without `pip install -e .` by adding the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from prometheus_client.parser import text_string_to_metric_families


def _scrape(url: str, client: httpx.Client) -> tuple[float, int, int, int]:
    """Return (kv_cache_pct, num_running, num_waiting, num_gpu_blocks)."""
    text = client.get(url).text
    pct = 0.0
    running = 0
    waiting = 0
    total_blocks = 0
    for fam in text_string_to_metric_families(text):
        if fam.name == "vllm:kv_cache_usage_perc":
            for s in fam.samples:
                pct = float(s.value) * 100.0
                break
        elif fam.name == "vllm:num_requests_running":
            for s in fam.samples:
                running = int(s.value)
                break
        elif fam.name == "vllm:num_requests_waiting":
            for s in fam.samples:
                waiting = int(s.value)
                break
        elif fam.name == "vllm:cache_config_info":
            for s in fam.samples:
                ngb = s.labels.get("num_gpu_blocks", "")
                if ngb and ngb != "None":
                    try:
                        total_blocks = int(ngb)
                    except ValueError:
                        pass
                break
    return pct, running, waiting, total_blocks


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default="http://localhost:8000/metrics")
    ap.add_argument("--duration", type=float, default=30.0,
                    help="seconds to probe (default 30)")
    ap.add_argument("--interval", type=float, default=0.1,
                    help="seconds between samples (default 0.1)")
    ap.add_argument("--quiet-zeros", action="store_true",
                    help="suppress consecutive zero rows (just count them)")
    args = ap.parse_args()

    print(f"# probing {args.url} every {args.interval*1000:.0f} ms "
          f"for {args.duration:.0f} s")
    print(f"# fire your request now in another terminal")
    print()
    print(f"{'t (s)':>7}  {'kv%':>8}  {'used':>5}  {'/total':>7}  "
          f"{'run':>3}  {'wait':>4}")
    print(f"{'-'*7}  {'-'*8}  {'-'*5}  {'-'*7}  {'-'*3}  {'-'*4}")

    start = time.perf_counter()
    last_total = 0
    peak_pct = 0.0
    peak_blocks = 0
    sample_count = 0
    zero_streak = 0

    with httpx.Client(timeout=2.0) as client:
        while True:
            t = time.perf_counter() - start
            if t > args.duration:
                break
            try:
                pct, running, waiting, total = _scrape(args.url, client)
            except Exception as e:
                print(f"{t:7.2f}  ERR: {e}")
                time.sleep(args.interval)
                continue
            if total > 0:
                last_total = total
            used = round((pct / 100.0) * last_total) if last_total else 0
            sample_count += 1
            if pct > peak_pct:
                peak_pct = pct
                peak_blocks = used

            if args.quiet_zeros and used == 0 and running == 0:
                zero_streak += 1
            else:
                if zero_streak > 0:
                    print(f"  ... {zero_streak} idle samples ...")
                    zero_streak = 0
                print(f"{t:7.2f}  {pct:7.3f}%  {used:5d}  {last_total:7d}  "
                      f"{running:3d}  {waiting:4d}")
            time.sleep(max(0, args.interval - (time.perf_counter() - start - t)))

    if zero_streak > 0:
        print(f"  ... {zero_streak} idle samples ...")
    print()
    print(f"# {sample_count} samples in {args.duration:.1f}s")
    print(f"# peak: {peak_pct:.3f}% = {peak_blocks} / {last_total} blocks")


if __name__ == "__main__":
    main()
