"""Per-request telemetry log widget.

Renders the most-recent N completed inferences as a scrolling list,
each row labeled with the question number and showing TTFT / TPOT /
ITL / TTLT / input-throughput / output-throughput.

Data comes from `stats.RequestLogTail`, which tails the JSONL file the
game process writes (`~/vllm-spark-game/requests.jsonl`).
"""

from __future__ import annotations

from rich.text import Text
from textual.widget import Widget


_KIND_STYLE = {
    # 20-Questions game
    "judge": "bright_cyan",       # judge answering a yes/no question
    "question": "bright_cyan",    # legacy alias for "judge" in old log entries
    "hint": "bright_yellow",
    "guess": "bright_magenta",
    "asker": "bright_blue",       # auto-mode: the LLM asker producing a Q
    # Pitch game (The Merch Negotiation)
    "pitch_judge": "gold1",       # merch keeper's conversational reply
    "pitch_verdict": "bright_red",# final tier-assignment call
    "pitcher": "medium_purple1",  # auto-mode: LLM pitcher producing a line
}


def _fmt_ms(v: float | None) -> str:
    if v is None:
        return "—"
    if v >= 10_000:
        return f"{v / 1000:.1f}s"
    if v >= 1_000:
        return f"{v / 1000:.2f}s"
    if v >= 100:
        return f"{int(v)}ms"
    return f"{v:.1f}ms"


def _fmt_tps(v: float | None) -> str:
    if v is None or v <= 0:
        return "—"
    if v >= 10_000:
        return f"{v / 1000:.1f}k tok/s"
    if v >= 100:
        return f"{int(v)} tok/s"
    return f"{v:.1f} tok/s"


def _fmt_tokens(v: int | None) -> str:
    if v is None or v <= 0:
        return "—"
    return f"{v:,}"


def _truncate(s: str, limit: int) -> str:
    s = s.replace("\n", " ").strip()
    if len(s) <= limit:
        return s
    return s[: max(1, limit - 1)].rstrip() + "…"


class RequestLogPanel(Widget):
    """Scrolling list of the last N completed requests."""

    DEFAULT_CSS = """
    RequestLogPanel {
        height: auto;
        width: 100%;
        margin-top: 0;
        margin-bottom: 0;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._entries: list[dict] = []

    def update_entries(self, entries: list[dict]) -> None:
        """Replace the buffer with the latest tail snapshot."""
        if entries == self._entries:
            return
        # Shallow copy; entries are dicts of primitives.
        self._entries = list(entries)
        # `layout=True` is critical: each entry is 4 lines, so adding/
        # removing entries changes the widget's natural height.  Without
        # it Textual reuses the height from the first render (often
        # just 1 line of "no requests yet") and clips subsequent
        # content.
        self.refresh(layout=True)

    def render(self) -> Text:
        if not self._entries:
            text = Text()
            text.append("(no requests yet — fire one from the game)",
                        style="grey39 italic")
            return text

        text = Text(no_wrap=True)
        # Render oldest-first so the newest sits at the bottom; users
        # scan top-down and the most recent is what they care about.
        # A blank line between entries keeps the 4-line blocks visually
        # separate so spectators can parse the panel at a glance.
        for i, e in enumerate(self._entries):
            if i > 0:
                text.append("\n\n")
            self._render_entry(text, e)
        return text

    @staticmethod
    def _render_entry(text: Text, e: dict) -> None:
        kind = (e.get("kind") or "question").lower()
        kind_style = _KIND_STYLE.get(kind, "bright_cyan")
        q_num = e.get("q_num")
        question = e.get("question") or ""
        response = e.get("response") or ""
        ttlt_ms = e.get("ttlt_ms")
        prompt_tokens = e.get("prompt_tokens")
        completion_tokens = e.get("completion_tokens")
        ttft_ms = e.get("ttft_ms")
        tpot_ms = e.get("tpot_ms")
        itl_p95_ms = e.get("itl_p95_ms")
        input_tps = e.get("input_tps")
        output_tps = e.get("output_tps")

        # Line 1: Q-num · kind · total latency
        header = f"Q{q_num if q_num is not None else '?'}"
        text.append(header, style=f"bold {kind_style}")
        text.append(f"  · {kind}", style=kind_style)
        text.append(f"  · {_fmt_ms(ttlt_ms)}", style="grey70")
        text.append("\n")

        # Line 2: the actual exchange.  Fixed yellow for the input and
        # bright_white for the response keeps Q and A visually
        # distinct regardless of `kind` (hint rows in particular had
        # yellow Q + bright_yellow A, which read as one blob).
        # Truncate so a long hint doesn't blow up the row height.
        text.append("   ")
        text.append(f"“{_truncate(question, 50)}”", style="yellow")
        text.append("  →  ", style="grey39")
        text.append(f"“{_truncate(response, 60)}”", style="bold bright_white")
        text.append("\n")

        # Line 3: latency breakdown
        text.append("   ")
        text.append(f"TTFT {_fmt_ms(ttft_ms)}", style="cyan")
        text.append("  ·  ", style="grey39")
        text.append(f"TPOT {_fmt_ms(tpot_ms)}/tok", style="cyan")
        text.append("  ·  ", style="grey39")
        text.append(f"ITL p95 {_fmt_ms(itl_p95_ms)}", style="cyan")
        text.append("  ·  ", style="grey39")
        text.append(f"TTLT {_fmt_ms(ttlt_ms)}", style="cyan")
        text.append("\n")

        # Line 4: token counts + throughput
        text.append("   ")
        text.append(
            f"in {_fmt_tokens(prompt_tokens)} @ {_fmt_tps(input_tps)}",
            style="green",
        )
        text.append("  ·  ", style="grey39")
        text.append(
            f"out {_fmt_tokens(completion_tokens)} @ {_fmt_tps(output_tps)}",
            style="green",
        )

        # Optional line 5: prefix-cache hit rate, shown on asker rows
        # where multi-turn history reuse is the natural story.  Other
        # rows include it too if present — it's useful telemetry — but
        # the asker is where it's most visually motivated.
        cache_hit_pct = e.get("cache_hit_pct")
        cached_tokens = e.get("cached_tokens")
        if cache_hit_pct is not None and cached_tokens:
            text.append("\n   ")
            text.append(
                f"prefix-cache {cache_hit_pct:5.1f}%  "
                f"({_fmt_tokens(cached_tokens)} / "
                f"{_fmt_tokens(prompt_tokens)} reused)",
                style="bright_magenta",
            )
