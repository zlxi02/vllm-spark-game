"""PagedAttention KV-cache block grid.

vLLM partitions its KV cache into fixed-size *blocks*; under PagedAttention
each request's tokens map to a list of these blocks rather than a
contiguous allocation.  This widget renders the entire pool as a grid
where each cell is one block — dim when free, bright when in use — so the
audience sees the cache fill up during inference and drain back between
games.

Note on the per-cell mapping: vLLM's Prometheus only reports the *total*
occupancy, not which physical block IDs are held.  We fill cells in
row-major order so the grid grows from the top-left as occupancy rises
and reverses when it falls.  The total count is real telemetry; the
spatial assignment is purely visual.
"""

from __future__ import annotations

from rich.text import Text
from textual.widget import Widget


# Glyphs and styles. Two-cells-per-character via half-block lets us pack
# the 994-block pool into roughly 50 × 10 visible rows.
_FILLED = "█"
_EMPTY = "·"
_PAD = " "

_STYLE_FILLED = "bold bright_green"
_STYLE_EMPTY = "grey39"


class BlockGrid(Widget):
    """A grid of PagedAttention KV blocks. One cell == one block."""

    DEFAULT_CSS = """
    BlockGrid {
        height: auto;
        width: auto;
        margin-top: 0;
        margin-bottom: 0;
        color: $text;
    }
    """

    DEFAULT_COLS = 50
    DEFAULT_ROWS = 20

    def __init__(
        self,
        cols: int = DEFAULT_COLS,
        rows: int = DEFAULT_ROWS,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._cols = cols
        self._rows = rows
        self._total = 0
        self._used = 0

    def render(self) -> Text:
        text = Text(no_wrap=True)
        for r in range(self._rows):
            for c in range(self._cols):
                idx = r * self._cols + c
                if self._total == 0 or idx >= self._total:
                    # Position is outside the actual block pool — leave blank
                    # so the grid silhouette reflects the real pool size.
                    text.append(_PAD)
                elif idx < self._used:
                    text.append(_FILLED, style=_STYLE_FILLED)
                else:
                    text.append(_EMPTY, style=_STYLE_EMPTY)
            if r < self._rows - 1:
                text.append("\n")
        return text

    def update_state(self, total: int, used: int) -> None:
        """Update the displayed total/used blocks; triggers a re-render."""
        used = max(0, min(used, total))
        if total == self._total and used == self._used:
            return
        self._total = total
        self._used = used
        self.refresh()
