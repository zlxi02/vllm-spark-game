"""Live GPU + host + vLLM telemetry panel.

Polls every second via Textual's set_interval. Designed to ALWAYS show
something moving:

- GPU util sparkline (always slightly fluctuating)
- Power, temperature (background)
- Host CPU%, load, RAM (always changing)
- Cumulative vLLM counters (only change on inference but we display them)
- KV-cache % bar (climbs during inference, drops back to 0)
- Cumulative tokens generated
- Engine uptime counter (always counting)
"""

from __future__ import annotations

import time

from textual.app import ComposeResult
from textual.reactive import reactive
from textual.widget import Widget
from textual.widgets import Label, ProgressBar, Sparkline, Static

from ..stats import (
    GpuPoller, GpuSnapshot, RequestLogTail, VllmPoller, VllmSnapshot, fmt_duration,
)
from .block_grid import BlockGrid
from .request_log import RequestLogPanel


class StatsPanel(Widget):
    """Right-hand-side telemetry panel."""

    DEFAULT_CSS = """
    StatsPanel {
        layout: vertical;
        padding: 1 2;
        background: $surface;
        border-left: heavy $primary;
        width: 40%;
        min-width: 38;
    }
    StatsPanel > .heading {
        color: $accent;
        text-style: bold;
        margin-bottom: 1;
    }
    StatsPanel .stat-line {
        color: $text;
        margin-bottom: 0;
    }
    StatsPanel .group-label {
        color: $text-muted;
        text-style: bold underline;
        margin-top: 1;
        margin-bottom: 0;
    }
    StatsPanel ProgressBar {
        height: 1;
    }
    StatsPanel Sparkline {
        height: 3;
        margin-top: 1;
        color: $accent;
    }
    """

    # Tick rate. 4 Hz catches the prefill spike that 1 Hz misses entirely.
    INTERVAL_SEC = 0.25
    # Sparkline scroll rate. Sparklines update once per second so the
    # graphics don't shift jitterily at 4 Hz — but the *numbers* in the
    # surrounding stat-lines update every tick.  We average the
    # in-between samples into one sparkline column.
    SPARK_INTERVAL_SEC = 1.0
    SPARK_TICKS_PER_UPDATE = max(1, int(SPARK_INTERVAL_SEC / INTERVAL_SEC))
    # 60 sparkline columns × SPARK_INTERVAL_SEC = 60 s of visible history.
    HISTORY_LEN = 60
    # How long to keep vLLM-engine activity values "lit up" after the
    # spike subsides, so a fast inference burst doesn't snap back to 0
    # before viewers can see it.  Specified in seconds; converted to ticks
    # so it stays the same wall-clock duration if INTERVAL_SEC changes.
    LATCH_HOLD_SEC = 3.0
    LATCH_TICKS = max(1, int(LATCH_HOLD_SEC / INTERVAL_SEC))
    # The block-grid release behavior lives in VllmPoller now: it
    # holds in-flight tokens for HOLD_AFTER_REQUEST_SEC after the last
    # observed activity, then snaps to 0.  No decay/latching here.

    def __init__(
        self,
        gpu: GpuPoller,
        vllm: VllmPoller,
        request_log: RequestLogTail | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._gpu = gpu
        self._vllm = vllm
        # Tail the JSONL request log the game process writes.  Owned here
        # so the standalone stats_app doesn't need to construct one.
        self._req_log = request_log if request_log is not None else RequestLogTail()
        self._mounted_at = time.time()
        # Sparkline columns (one per second). Per-tick samples accumulate
        # in the *_pending lists and are averaged into the columns at the
        # slow update cadence.
        self._gpu_history: list[float] = []
        self._tps_history: list[float] = []
        self._cpu_history: list[float] = []
        self._gpu_pending: list[float] = []
        self._tps_pending: list[float] = []
        self._cpu_pending: list[float] = []
        self._spark_tick: int = 0
        # Short ring buffers for "afterglow" of vLLM engine stats.
        self._kv_latch: list[float] = []
        self._gen_tps_latch: list[float] = []
        self._prompt_tps_latch: list[float] = []
        self._running_latch: list[int] = []

    def compose(self) -> ComposeResult:
        yield Label("[ vLLM Live Telemetry ]", classes="heading")
        yield Static("uptime —", id="uptime", classes="stat-line")

        # ── vLLM Engine (top) ─────────────────────────────────────────
        yield Label("vLLM Engine", classes="group-label")
        yield Static("status: ?", id="vllm-status", classes="stat-line")
        yield Static("KV cache 0%", id="kv-cache", classes="stat-line")
        yield ProgressBar(total=100, show_eta=False, show_percentage=False, id="kv-cache-bar")
        yield Static(
            "PagedAttention blocks  0 / 0",
            id="kv-blocks-caption",
            classes="stat-line",
        )
        yield BlockGrid(id="kv-blocks-grid")
        yield Label("Scheduler", classes="group-label")
        yield Static("requests run=0 wait=0   completed=0", id="vllm-reqs", classes="stat-line")
        yield Static("gen 0.0 tok/s   prompt 0.0 tok/s", id="vllm-tps", classes="stat-line")
        yield Sparkline([0] * self.HISTORY_LEN, id="tps-spark")
        yield Static("tokens   gen=0   prompt=0   prefix-cache 0.0%", id="vllm-totals", classes="stat-line")

        # ── Recent requests (per-request telemetry from game JSONL) ───
        yield Label("Recent requests", classes="group-label")
        yield RequestLogPanel(id="req-log")

        # ── Memory (unified, top) ─────────────────────────────────────
        yield Label("Memory (unified)", classes="group-label")
        yield Static("0 / 0 MiB", id="gpu-mem", classes="stat-line")
        yield ProgressBar(total=100, show_eta=False, show_percentage=False, id="gpu-mem-bar")

        # ── GPU (below) ───────────────────────────────────────────────
        yield Label("GPU (NVIDIA GB10)", classes="group-label")
        yield Static("util 0%   power 0 W   temp 0°C", id="gpu-other", classes="stat-line")
        yield Sparkline([0] * self.HISTORY_LEN, id="gpu-util-spark")

        # ── Host CPU (below) ──────────────────────────────────────────
        yield Label("Host CPU", classes="group-label")
        yield Static("CPU 0%   load 0.00", id="cpu-other", classes="stat-line")
        yield Sparkline([0] * self.HISTORY_LEN, id="cpu-spark")

        yield Label("Last response", classes="group-label")
        yield Static("(no requests yet)", id="last-resp", classes="stat-line")

    def on_mount(self) -> None:
        self.set_interval(self.INTERVAL_SEC, self._tick)

    async def _tick(self) -> None:
        gpu = self._gpu.snapshot()
        vllm = await self._vllm.snapshot()
        # Pick up any new JSONL entries the game wrote since last tick.
        req_entries = self._req_log.poll()
        self.query_one("#req-log", RequestLogPanel).update_entries(req_entries)
        self._render_panels(gpu, vllm)

    def _render_panels(self, gpu: GpuSnapshot, vllm: VllmSnapshot) -> None:
        # Uptime
        up = time.time() - self._mounted_at
        self.query_one("#uptime", Static).update(
            f"[dim]uptime[/dim] [b]{fmt_duration(up)}[/b]    "
            f"[dim]model[/dim] [b]Nemotron-3-Super-120B-A12B-NVFP4[/b]"
        )

        # ── vLLM (with afterglow on engine activity) ──────────────────
        if vllm.healthy:
            dot = "[green]●[/green]"
            self.query_one("#vllm-status", Static).update(f"status: {dot} connected")
        else:
            dot = "[red]●[/red]"
            self.query_one("#vllm-status", Static).update(
                f"status: {dot} unreachable (localhost:8000/metrics)"
            )

        # Latch: each tick pushes the new sample, we display max-of-last-N.
        # That keeps a value "lit up" for ~3 seconds after a burst.
        def _latch(buf: list, value, n: int = self.LATCH_TICKS):
            buf.append(value)
            if len(buf) > n:
                del buf[0]
            return buf

        kv_buf = _latch(self._kv_latch, float(vllm.kv_cache_pct))
        gen_buf = _latch(self._gen_tps_latch, float(vllm.generation_tps))
        prompt_buf = _latch(self._prompt_tps_latch, float(vllm.prompt_tps))
        run_buf = _latch(self._running_latch, int(vllm.running_requests))

        kv_disp = max(kv_buf)
        gen_disp = max(gen_buf)
        prompt_disp = max(prompt_buf)
        run_disp = max(run_buf)

        self.query_one("#kv-cache", Static).update(f"KV cache  [b]{kv_disp:5.1f}%[/b]")
        self.query_one("#kv-cache-bar", ProgressBar).update(progress=kv_disp)

        # PagedAttention block grid.
        #
        # vLLM's `kv_cache_usage_perc` is flat-per-request on hybrid
        # Mamba/attention models (Nemotron-Super), so we drive the grid
        # from a token-count-based estimate computed in stats.py.  The
        # poller also handles the post-request hold (~2 s) before
        # snapping back to 0, so the panel just renders whatever the
        # snapshot reports.
        used_disp = vllm.estimated_kv_blocks
        self.query_one("#kv-blocks-grid", BlockGrid).update_state(
            total=vllm.kv_total_blocks,
            used=used_disp,
        )
        self.query_one("#kv-blocks-caption", Static).update(
            f"PagedAttention blocks  [b]{used_disp}[/b] / "
            f"[b]{vllm.kv_total_blocks}[/b]  "
            f"[dim](est. from {vllm.in_flight_tokens:,} live tokens · "
            f"~33 tok/block)[/dim]"
        )
        phase_label = {
            "idle":    "[dim]· idle[/dim]      ",
            "queued":  "[yellow]… queued[/yellow]    ",
            "prefill": "[orange1]▶ prefill[/orange1]   ",
            "decode":  "[bright_green]▶ decode[/bright_green]    ",
        }.get(vllm.phase, "[dim]· idle[/dim]      ")
        self.query_one("#vllm-reqs", Static).update(
            f"{phase_label}  "
            f"run=[b]{run_disp}[/b]  "
            f"wait=[b]{vllm.waiting_requests}[/b]  "
            f"completed=[b]{int(vllm.request_success_total)}[/b]"
        )
        self.query_one("#vllm-tps", Static).update(
            f"gen [b]{gen_disp:>5.1f}[/b] tok/s   "
            f"prompt [b]{prompt_disp:>5.1f}[/b] tok/s"
        )
        # Sparklines update once per second so they don't shift
        # jitterily at our 4 Hz polling rate.  We accumulate raw samples
        # in *_pending each tick and push their average to the visible
        # history at the slow update cadence.
        self._tps_pending.append(float(vllm.generation_tps))
        self._gpu_pending.append(float(gpu.util_pct))
        self._cpu_pending.append(float(gpu.cpu_pct))
        self._spark_tick = (self._spark_tick + 1) % self.SPARK_TICKS_PER_UPDATE
        if self._spark_tick == 0:
            for hist, pend in (
                (self._tps_history, self._tps_pending),
                (self._gpu_history, self._gpu_pending),
                (self._cpu_history, self._cpu_pending),
            ):
                if pend:
                    hist.append(sum(pend) / len(pend))
                    pend.clear()
                if len(hist) > self.HISTORY_LEN:
                    del hist[: len(hist) - self.HISTORY_LEN]
            self.query_one("#tps-spark", Sparkline).data = list(self._tps_history)
            self.query_one("#gpu-util-spark", Sparkline).data = list(self._gpu_history)
            self.query_one("#cpu-spark", Sparkline).data = list(self._cpu_history)
        self.query_one("#vllm-totals", Static).update(
            f"tokens   gen=[b]{int(vllm.generation_tokens_total):,}[/b]   "
            f"prompt=[b]{int(vllm.prompt_tokens_total):,}[/b]   "
            f"prefix-cache [b]{vllm.prefix_cache_hit_pct:.1f}%[/b]"
        )

        # ── Memory (unified) ──────────────────────────────────────────
        self.query_one("#gpu-mem", Static).update(
            f"used  [b]{gpu.mem_used_mib:>6,}[/b] / {gpu.mem_total_mib:>6,} MiB "
            f"({gpu.mem_pct:5.1f}%)  [dim]{gpu.mem_source}[/dim]"
        )
        self.query_one("#gpu-mem-bar", ProgressBar).update(progress=gpu.mem_pct)

        # ── GPU ───────────────────────────────────────────────────────
        self.query_one("#gpu-other", Static).update(
            f"util [b]{gpu.util_pct:>3}%[/b]   "
            f"power [b]{gpu.power_w:>5.1f}[/b] W   "
            f"temp [b]{gpu.temp_c}[/b]°C"
        )

        # ── Host CPU ──────────────────────────────────────────────────
        self.query_one("#cpu-other", Static).update(
            f"CPU [b]{gpu.cpu_pct:>5.1f}%[/b]   load1 [b]{gpu.load1:>4.2f}[/b]"
        )

    def update_last_response(self, ttft_ms: float | None, tok_per_s: float | None) -> None:
        ttft_str = f"{ttft_ms:.0f} ms" if ttft_ms is not None else "—"
        tps_str = f"{tok_per_s:.1f} tok/s" if tok_per_s is not None else "—"
        self.query_one("#last-resp", Static).update(
            f"TTFT [b]{ttft_str}[/b]   gen [b]{tps_str}[/b]"
        )
