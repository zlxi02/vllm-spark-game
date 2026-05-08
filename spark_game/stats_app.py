"""Standalone telemetry app — runs in its own terminal alongside the game.

Renders the same StatsPanel the game used to embed, but full-screen. Polls
the same NVML + vLLM /metrics endpoints; independent of the game process.

Run:
    spark-stats           # via console_scripts
    python -m spark_game.stats_app
"""

from __future__ import annotations

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Footer, Header

from .stats import GpuPoller, VllmPoller
from .widgets.stats_panel import StatsPanel


class StatsApp(App):
    """Just the live telemetry panel, full-screen."""

    CSS = """
    Screen {
        background: $background;
    }
    StatsPanel {
        width: 100%;
        border-left: none;
        padding: 1 2;
    }
    """

    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit", show=True),
    ]

    TITLE = "🦞 vLLM Live Telemetry — Nemotron on DGX Spark"

    def __init__(self) -> None:
        super().__init__()
        self._gpu = GpuPoller()
        self._vllm = VllmPoller()

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield StatsPanel(self._gpu, self._vllm, id="stats")
        yield Footer()

    async def action_quit(self) -> None:
        try:
            await self._vllm.aclose()
        except Exception:
            pass
        try:
            self._gpu.shutdown()
        except Exception:
            pass
        self.exit()


def main() -> None:
    StatsApp().run()


if __name__ == "__main__":
    main()
