"""Telemetry collectors: GPU (NVML) + host (psutil) + vLLM (Prometheus /metrics).

Sync at the wire level but called from Textual's async loop. NVML/psutil
calls are sub-ms; /metrics is a localhost HTTP request via httpx.

Also hosts `RequestLogTail`, which reads the JSONL request log the game
process writes (`~/vllm-spark-game/requests.jsonl`).  The stats panel uses it
to display the most-recent N completed requests.
"""

from __future__ import annotations

import json
import math
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import psutil
import pynvml
from prometheus_client.parser import text_string_to_metric_families


# Append-only telemetry log written by the game process.  Mirrors
# `game.REQUESTS_LOG` — duplicated here so stats_app doesn't need to
# import from game.py.
REQUESTS_LOG_PATH: Path = Path.home() / "vllm-spark-game" / "requests.jsonl"


# ── GPU + host snapshots ──────────────────────────────────────────────────


@dataclass
class GpuSnapshot:
    name: str = "?"
    # Spark's unified memory means NVML returns 0/N/A for total/used.
    # We fall back to host RAM (psutil) and report it here for parity.
    mem_used_mib: int = 0
    mem_total_mib: int = 0
    mem_source: str = "host"  # "nvml" or "host" (unified)
    util_pct: int = 0
    power_w: float = 0.0
    temp_c: int = 0
    cpu_pct: float = 0.0   # host
    load1: float = 0.0     # 1-minute load average

    @property
    def mem_pct(self) -> float:
        return (self.mem_used_mib / self.mem_total_mib * 100) if self.mem_total_mib else 0.0


@dataclass
class VllmSnapshot:
    healthy: bool = False
    # Coarse engine phase derived from per-tick counter deltas:
    #   "idle"     — nothing running, no counters moved
    #   "queued"   — request running but no token deltas this tick
    #   "prefill"  — prompt_tokens_total advanced (consuming the prompt)
    #   "decode"   — generation_tokens_total advanced (streaming output)
    phase: str = "idle"
    kv_cache_pct: float = 0.0
    # PagedAttention block accounting.
    #
    # `kv_total_blocks` and `kv_block_size` come straight from
    # `vllm:cache_config_info`.  `kv_used_blocks` is derived from
    # `kv_cache_usage_perc` × total — but for hybrid Mamba/attention
    # models like Nemotron-Super, that metric is effectively flat per
    # request (vLLM's attention layers don't grow their block holdings
    # during decode).  So we *also* compute an estimated live block
    # count from the per-token counters; that's what the grid renders.
    kv_total_blocks: int = 0
    kv_used_blocks: int = 0          # raw — what vLLM literally reports
    kv_block_size: int = 0
    in_flight_tokens: int = 0        # tokens added since the last idle window
    estimated_kv_blocks: int = 0     # ceil(in_flight_tokens / TOKENS_PER_BLOCK)
    running_requests: int = 0
    waiting_requests: int = 0
    prompt_tokens_total: float = 0.0
    generation_tokens_total: float = 0.0
    request_success_total: float = 0.0
    prefix_cache_hit_pct: float = 0.0
    prompt_tps: float = 0.0
    generation_tps: float = 0.0
    last_polled_at: float = 0.0


class GpuPoller:
    """Snapshot-on-demand. NVML init once, no sustained handle leak."""

    def __init__(self, device_index: int = 0) -> None:
        try:
            pynvml.nvmlInit()
            self._handle = pynvml.nvmlDeviceGetHandleByIndex(device_index)
            name = pynvml.nvmlDeviceGetName(self._handle)
            self._name = name.decode() if isinstance(name, bytes) else name
            self._nvml_ok = True
        except pynvml.NVMLError as e:
            self._handle = None
            self._name = f"NVML error: {e}"
            self._nvml_ok = False

    def snapshot(self) -> GpuSnapshot:
        # GPU side via NVML
        util_pct = 0
        power_w = 0.0
        temp_c = 0
        nvml_used_mib = 0
        nvml_total_mib = 0
        if self._nvml_ok and self._handle is not None:
            try:
                util = pynvml.nvmlDeviceGetUtilizationRates(self._handle)
                util_pct = util.gpu
            except pynvml.NVMLError:
                pass
            try:
                power_w = pynvml.nvmlDeviceGetPowerUsage(self._handle) / 1000.0
            except pynvml.NVMLError:
                pass
            try:
                temp_c = pynvml.nvmlDeviceGetTemperature(self._handle, pynvml.NVML_TEMPERATURE_GPU)
            except pynvml.NVMLError:
                pass
            try:
                mem = pynvml.nvmlDeviceGetMemoryInfo(self._handle)
                nvml_used_mib = mem.used // (1024 * 1024)
                nvml_total_mib = mem.total // (1024 * 1024)
            except pynvml.NVMLError:
                pass

        # On Spark / GB10 unified memory NVML returns 0 for memory. Fall back
        # to host RAM (psutil) so the panel shows something meaningful.
        if nvml_total_mib == 0:
            vm = psutil.virtual_memory()
            mem_used_mib = (vm.total - vm.available) // (1024 * 1024)
            mem_total_mib = vm.total // (1024 * 1024)
            mem_source = "host (unified)"
        else:
            mem_used_mib = nvml_used_mib
            mem_total_mib = nvml_total_mib
            mem_source = "nvml"

        # Host CPU + load (cheap)
        cpu_pct = psutil.cpu_percent(interval=None)
        try:
            load1 = psutil.getloadavg()[0]
        except (AttributeError, OSError):
            load1 = 0.0

        return GpuSnapshot(
            name=self._name,
            mem_used_mib=int(mem_used_mib),
            mem_total_mib=int(mem_total_mib),
            mem_source=mem_source,
            util_pct=util_pct,
            power_w=power_w,
            temp_c=temp_c,
            cpu_pct=cpu_pct,
            load1=load1,
        )

    def shutdown(self) -> None:
        if self._nvml_ok:
            try:
                pynvml.nvmlShutdown()
            except pynvml.NVMLError:
                pass


class VllmPoller:
    """Polls vLLM Prometheus /metrics. Computes throughput as deltas."""

    # vLLM's `kv_cache_usage_perc` is flat-per-request for hybrid
    # Mamba/attention models, so the block grid uses an estimate from
    # live token counts instead.  We assume the operator's vLLM was
    # launched with --max-model-len matching MAX_MODEL_LEN below; for
    # our Nemotron-Super setup this gives ~33 tokens per visualized
    # block (32768 / 994 GPU blocks).
    MAX_MODEL_LEN: int = 32768

    # Hold the in-flight estimate for this many seconds after the last
    # observed activity, then snap to 0.  This both (a) lets the eye
    # register the peak, and (b) catches requests that fire and
    # complete entirely between two of our polls — those still bump
    # the cumulative token counters so we know they happened.
    HOLD_AFTER_REQUEST_SEC: float = 2.0

    def __init__(self, base_url: str = "http://localhost:8000") -> None:
        self._url = f"{base_url.rstrip('/')}/metrics"
        self._client = httpx.AsyncClient(timeout=2.0)
        self._prev_prompt: float = 0.0
        self._prev_gen: float = 0.0
        self._prev_at: float = 0.0
        # cache_config_info is static across the run; cache it once we read it.
        self._kv_total_blocks: int = 0
        self._kv_block_size: int = 0
        # Idle-baseline for the "in-flight tokens" estimate.  While
        # outside a request's hold window, we keep these in sync with
        # the cumulative token counters; while a request is active (or
        # within HOLD_AFTER_REQUEST_SEC of activity), we freeze the
        # baseline and measure deltas against it.
        self._idle_baseline_prompt: float = 0.0
        self._idle_baseline_gen: float = 0.0
        self._idle_baseline_seen: bool = False
        # Wall-clock time of the most recent observation that *something*
        # was happening — either running >= 1 OR token counters moved.
        # Used to decide whether we're still inside the hold window.
        self._last_active_at: float = 0.0

    async def snapshot(self) -> VllmSnapshot:
        now = time.perf_counter()
        try:
            resp = await self._client.get(self._url)
            resp.raise_for_status()
            text = resp.text
        except (httpx.HTTPError, OSError):
            return VllmSnapshot(healthy=False, last_polled_at=time.time())

        snap = VllmSnapshot(healthy=True, last_polled_at=time.time())
        prefix_queries = 0.0
        prefix_hits = 0.0
        try:
            for fam in text_string_to_metric_families(text):
                name = fam.name
                if name == "vllm:kv_cache_usage_perc":
                    for sample in fam.samples:
                        snap.kv_cache_pct = float(sample.value) * 100.0
                        break
                elif name == "vllm:num_requests_running":
                    for sample in fam.samples:
                        snap.running_requests = int(sample.value)
                        break
                elif name == "vllm:num_requests_waiting":
                    for sample in fam.samples:
                        snap.waiting_requests = int(sample.value)
                        break
                elif name == "vllm:prompt_tokens":
                    for sample in fam.samples:
                        if sample.name.endswith("_total"):
                            snap.prompt_tokens_total = float(sample.value)
                            break
                elif name == "vllm:generation_tokens":
                    for sample in fam.samples:
                        if sample.name.endswith("_total"):
                            snap.generation_tokens_total = float(sample.value)
                            break
                elif name == "vllm:request_success":
                    for sample in fam.samples:
                        if sample.name.endswith("_total"):
                            snap.request_success_total = float(sample.value)
                            break
                elif name == "vllm:prefix_cache_queries":
                    for sample in fam.samples:
                        if sample.name.endswith("_total"):
                            prefix_queries = float(sample.value)
                            break
                elif name == "vllm:prefix_cache_hits":
                    for sample in fam.samples:
                        if sample.name.endswith("_total"):
                            prefix_hits = float(sample.value)
                            break
                elif name == "vllm:cache_config_info" and self._kv_total_blocks == 0:
                    # Static; data lives in labels (sample value is constant 1.0).
                    for sample in fam.samples:
                        ngb = sample.labels.get("num_gpu_blocks", "")
                        bs = sample.labels.get("block_size", "")
                        try:
                            if ngb and ngb != "None":
                                self._kv_total_blocks = int(ngb)
                            if bs and bs != "None":
                                self._kv_block_size = int(bs)
                        except ValueError:
                            pass
                        break
        except Exception:
            return VllmSnapshot(healthy=True, last_polled_at=time.time())

        # Derived: per-block grid state.
        snap.kv_total_blocks = self._kv_total_blocks
        snap.kv_block_size = self._kv_block_size
        if snap.kv_total_blocks > 0:
            snap.kv_used_blocks = round(
                (snap.kv_cache_pct / 100.0) * snap.kv_total_blocks
            )

        # Estimated live block count, derived from per-token counters
        # rather than vLLM's kv_cache_usage_perc (which doesn't track
        # decode growth on hybrid Mamba/attention models).
        #
        # We treat the system as "active" if either (a) a request is
        # currently running, or (b) the cumulative token counters
        # advanced since the previous tick (which catches requests
        # that fire and finish entirely between two of our polls —
        # short Yes/No replies in particular).  While active, the
        # baseline is frozen and in_flight = current - baseline.  Once
        # HOLD_AFTER_REQUEST_SEC has passed with no activity, we roll
        # the baseline forward and in_flight snaps to 0.
        prompt_delta = snap.prompt_tokens_total - self._prev_prompt
        gen_delta = snap.generation_tokens_total - self._prev_gen
        is_active_now = (
            snap.running_requests >= 1
            or prompt_delta > 0
            or gen_delta > 0
        )
        if is_active_now:
            self._last_active_at = now
        within_hold = (now - self._last_active_at) < self.HOLD_AFTER_REQUEST_SEC

        if within_hold and self._idle_baseline_seen:
            in_flight = (
                (snap.prompt_tokens_total - self._idle_baseline_prompt)
                + (snap.generation_tokens_total - self._idle_baseline_gen)
            )
            snap.in_flight_tokens = max(0, int(round(in_flight)))
        else:
            self._idle_baseline_prompt = snap.prompt_tokens_total
            self._idle_baseline_gen = snap.generation_tokens_total
            self._idle_baseline_seen = True
            snap.in_flight_tokens = 0

        if snap.kv_total_blocks > 0 and self.MAX_MODEL_LEN > 0:
            tokens_per_block = max(
                1, math.ceil(self.MAX_MODEL_LEN / snap.kv_total_blocks)
            )
            est = math.ceil(snap.in_flight_tokens / tokens_per_block)
            snap.estimated_kv_blocks = min(est, snap.kv_total_blocks)

        # Derived engine phase. Decode dominates over prefill when both
        # advance in the same tick — by the time we observe a gen-token
        # delta, prefill must have completed for that sequence.
        # On the very first snapshot we don't have a reliable prev for
        # deltas, so fall back to the running/waiting gauges only to
        # avoid a spurious "decode" reading from cumulative-counter
        # bootstrapping.
        if self._prev_at == 0:
            if snap.running_requests >= 1 or snap.waiting_requests >= 1:
                snap.phase = "queued"
            else:
                snap.phase = "idle"
        elif gen_delta > 0:
            snap.phase = "decode"
        elif prompt_delta > 0:
            snap.phase = "prefill"
        elif snap.running_requests >= 1:
            snap.phase = "queued"
        elif snap.waiting_requests >= 1:
            snap.phase = "queued"
        else:
            snap.phase = "idle"

        if prefix_queries > 0:
            snap.prefix_cache_hit_pct = (prefix_hits / prefix_queries) * 100.0

        if self._prev_at > 0:
            dt = now - self._prev_at
            if dt > 0:
                snap.prompt_tps = max(0.0, (snap.prompt_tokens_total - self._prev_prompt) / dt)
                snap.generation_tps = max(0.0, (snap.generation_tokens_total - self._prev_gen) / dt)
        self._prev_prompt = snap.prompt_tokens_total
        self._prev_gen = snap.generation_tokens_total
        self._prev_at = now
        return snap

    async def aclose(self) -> None:
        await self._client.aclose()


# ── App-level uptime ──────────────────────────────────────────────────────


def fmt_duration(seconds: float) -> str:
    """`123` → `2m03s`, `7280` → `2h01m`."""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    h = s // 3600
    m = (s % 3600) // 60
    return f"{h}h{m:02d}m"


# ── Per-request telemetry tail ───────────────────────────────────────────


class RequestLogTail:
    """Tails the JSONL request log (`~/vllm-spark-game/requests.jsonl`).

    The game process appends one JSON line per completed inference.
    `poll()` reads any new bytes since the last call and keeps the most
    recent `max_entries` parsed entries in a bounded deque.

    Robust to:
      - file not existing yet (returns empty)
      - file being truncated/rotated (we detect a size shrink and rewind)
      - malformed lines (skipped silently)
    """

    def __init__(
        self,
        path: Path = REQUESTS_LOG_PATH,
        max_entries: int = 8,
    ) -> None:
        self._path = Path(path)
        self._entries: deque[dict] = deque(maxlen=max_entries)
        self._offset: int = 0
        self._inode: int | None = None
        # Seed: if the file exists at startup, replay it so the panel
        # populates immediately with whatever the most-recent game has
        # written.  `_ingest_lines` honors `game_start` sentinels by
        # clearing the deque, so we naturally land on just the current
        # game's entries.  After the initial read we tail from EOF.
        if self._path.exists():
            try:
                with self._path.open("r", encoding="utf-8") as f:
                    self._ingest_lines(f.read())
                st = self._path.stat()
                self._offset = st.st_size
                self._inode = st.st_ino
            except OSError:
                pass

    def _ingest_lines(self, text: str) -> None:
        """Parse JSONL chunk, applying `game_start` resets along the way."""
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("kind") == "game_start":
                # Boundary marker: clear the visible buffer, don't show
                # the sentinel itself.
                self._entries.clear()
                continue
            self._entries.append(entry)

    @property
    def entries(self) -> list[dict]:
        """Snapshot of buffered entries (oldest first)."""
        return list(self._entries)

    def poll(self) -> list[dict]:
        """Read new lines since last poll, return current buffer."""
        if not self._path.exists():
            self._offset = 0
            self._inode = None
            return self.entries
        try:
            st = self._path.stat()
        except OSError:
            return self.entries

        # Detect rotation/truncation: inode changed or file shrunk.
        if self._inode is not None and st.st_ino != self._inode:
            self._offset = 0
        elif st.st_size < self._offset:
            self._offset = 0
        self._inode = st.st_ino

        if st.st_size <= self._offset:
            return self.entries

        try:
            with self._path.open("r", encoding="utf-8") as f:
                f.seek(self._offset)
                new_text = f.read()
                self._offset = f.tell()
        except OSError:
            return self.entries

        self._ingest_lines(new_text)
        return self.entries
