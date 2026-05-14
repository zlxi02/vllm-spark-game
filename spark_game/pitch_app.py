"""Entry point: Textual App for "The Merch Negotiation".

Sibling to `spark_game.app`.  Same vLLM backend, same chat widget,
same stats panel, same redemption/request-log files — different game.

Key bindings:
    Ctrl-N    → start a new negotiation
    Ctrl-A    → toggle auto-run (LLM pitcher vs LLM keeper)
    Ctrl-Q    → quit
    /verdict  → typed in the input field — end negotiation, get a tier
    /giveup   → typed in the input field — concede (consolation sticker)
"""

from __future__ import annotations

import asyncio
import random
import time

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Footer, Header, Input

from .game import append_request_log, log_game_start
from .llm import LLM, StreamStats
from .pitch_game import (
    MAX_PITCH_TURNS,
    PitchGameState,
    PitchState,
    apply_score_delta,
    concede,
    record_pitch_turn,
    record_verdict,
    reset,
)
from .pitch_player import PitchAutoPitcher
from .prompts import parse_pitch_judge_reply
from .tiers import (
    LOSE_TIER,
    PITCH_MAX_SCORE,
    WATER_BOTTLE_TIER,
    pitch_tier_for_score,
)
from .widgets.chat_panel import ChatPanel


class PitchGameApp(App):
    """The Merch Negotiation, on the DGX Spark."""

    CSS = """
    Screen {
        background: $background;
    }
    Header {
        height: 1;
        background: $primary;
        color: $text;
    }
    ChatPanel {
        width: 100%;
    }
    """

    BINDINGS = [
        # priority=True so Input widget's Ctrl-A/N (Emacs bindings)
        # don't shadow ours.
        Binding("ctrl+n", "new_game", "New game", show=True, priority=True),
        Binding("ctrl+a", "toggle_auto", "Auto-run", show=True, priority=True),
        Binding("ctrl+q", "quit", "Quit", show=True, priority=True),
    ]

    TITLE = "Inferact Merch Negotiation, vLLM on the DGX Spark"

    # How long to pause after a game ends in auto mode before starting
    # a new one.  Same knob as the 20Q app.
    AUTO_RESTART_DELAY_SEC: float = 5.0

    def __init__(self) -> None:
        super().__init__()
        self._llm = LLM()
        self._game: PitchGameState = reset()
        self._busy: bool = False  # locks input while LLM call in flight
        self._pitcher = PitchAutoPitcher(self._llm)
        self._auto_running: bool = False
        self._auto_task: asyncio.Task | None = None

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield ChatPanel(id="chat")
        yield Footer()

    async def on_mount(self) -> None:
        # Pre-warm so the first judge reply isn't cold.
        asyncio.create_task(self._llm.warmup())
        chat = self.query_one(ChatPanel)
        chat.show_pitch_intro()
        log_game_start()

    # ── Bindings ───────────────────────────────────────────────────────────

    async def action_new_game(self) -> None:
        await self._stop_auto()
        self._game = reset()
        chat = self.query_one(ChatPanel)
        chat.hide_reward_banner()
        chat.show_pitch_intro()
        log_game_start()

    async def action_quit(self) -> None:
        await self._stop_auto()
        self.exit()

    async def action_toggle_auto(self) -> None:
        chat = self.query_one(ChatPanel)
        if self._auto_running:
            await self._stop_auto()
            chat.complete_streaming_response(
                "[dim italic]auto-run paused — type your own pitch, or "
                "Ctrl-A to resume[/]"
            )
            return
        if self._game.is_terminal:
            chat.complete_streaming_response(
                "Start a new game first (Ctrl-N) — this one is over."
            )
            return
        if self._auto_task is not None and not self._auto_task.done():
            return
        chat.complete_streaming_response(
            "[dim italic]auto-run started — Ctrl-A to stop[/]"
        )
        self._auto_running = True
        self._auto_task = asyncio.create_task(self._auto_run_loop())

    async def _stop_auto(self) -> None:
        if not self._auto_running and (
            self._auto_task is None or self._auto_task.done()
        ):
            return
        self._auto_running = False
        if self._auto_task is not None:
            try:
                await asyncio.wait_for(self._auto_task, timeout=10.0)
            except (asyncio.TimeoutError, Exception):
                pass
        self._auto_task = None

    # ── Input dispatcher ───────────────────────────────────────────────────

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if self._busy:
            return
        text = (event.value or "").strip()
        event.input.value = ""
        if not text:
            return

        chat = self.query_one(ChatPanel)
        g = self._game

        # Slash commands.
        if text.lower() in ("/giveup", "/forfeit", "/concede"):
            await self._handle_giveup()
            return
        if text.lower() in ("/verdict", "/judge", "/decide"):
            await self._handle_verdict()
            return

        # In a terminal state, ignore (input should be disabled but just
        # in case).
        if g.is_terminal:
            return

        await self._handle_negotiation_turn(text)

    # ── Game-flow helpers ──────────────────────────────────────────────────

    async def _handle_negotiation_turn(self, text: str) -> None:
        """Player makes a pitch line; judge replies + emits a SCORE delta."""
        chat = self.query_one(ChatPanel)
        g = self._game
        chat.add_user_message(text)
        self._busy = True
        try:
            buf = ""
            async for chunk in self._llm.pitch_judge_stream(g.turns, text):
                buf += chunk
            # Parse out the hidden SCORE line; the player only sees the reply.
            delta, reply = parse_pitch_judge_reply(buf)
            chat.complete_streaming_response(reply)
            # Blank line after each AI reply so each Player/AI exchange
            # is visually grouped — pitch-only readability nicety.
            from textual.widgets import RichLog as _RL
            chat.query_one("#transcript", _RL).write("")
            record_pitch_turn(g, text, reply)
            new_score = apply_score_delta(g, delta)
            chat.update_pitch_bar(new_score)
            chat.update_pitch_footer(g.turn_count, MAX_PITCH_TURNS)
            self._log_request(
                kind="pitch_judge",
                turn=g.turn_count,
                player=text,
                response=f"[{delta:+d}] {reply}"[:200],
            )
        except Exception as e:
            chat.complete_streaming_response(f"[red]Keeper error: {e}[/red]")
            self._busy = False
            return
        finally:
            self._busy = False

        # End-of-game checks: max bar → auto-award water bottle.
        # Turn cap → take whatever tier the score lands in.
        if g.score >= PITCH_MAX_SCORE:
            await self._finalize_award(
                f"The keeper's mood maxed out at {g.score}/100 — "
                "you've earned the water bottle."
            )
        elif g.turn_count >= MAX_PITCH_TURNS:
            await self._finalize_award(
                f"Eight turns is the cap. Final mood: {g.score}/100."
            )

    async def _handle_verdict(self) -> None:
        """Player called for an early verdict — lock in the current tier."""
        g = self._game
        if g.is_terminal:
            return
        if not g.turns:
            # No pitch made at all — treat as concede.
            await self._handle_giveup()
            return
        await self._finalize_award(
            f"Verdict called early at mood {g.score}/100."
        )

    async def _finalize_award(self, reason: str) -> None:
        """Map the current score to a tier and end the game."""
        chat = self.query_one(ChatPanel)
        g = self._game
        if g.is_terminal:
            return
        tier = pitch_tier_for_score(g.score)
        record_verdict(g, tier, reason)
        chat.show_pitch_result(tier, reason, g.reward_code or "(no code)")

    async def _handle_giveup(self) -> None:
        chat = self.query_one(ChatPanel)
        g = self._game
        if g.is_terminal:
            return
        chat.add_user_message("/giveup")
        concede(g)
        chat.show_pitch_result(
            LOSE_TIER,
            "Player conceded.",
            g.reward_code or "(no code)",
            conceded=True,
        )

    # ── Auto-run loop ──────────────────────────────────────────────────────

    async def _auto_start_new_game(self) -> bool:
        chat = self.query_one(ChatPanel)
        self._game = reset()
        chat.hide_reward_banner()
        chat.show_pitch_intro()
        log_game_start()
        await asyncio.sleep(0.6)
        return self._auto_running

    async def _auto_run_loop(self) -> None:
        try:
            input_widget = self.query_one("#input", Input)
            chat = self.query_one(ChatPanel)
            while self._auto_running:
                g = self._game

                if g.is_terminal:
                    chat.complete_streaming_response(
                        f"[dim italic]Auto-restarting in "
                        f"{int(self.AUTO_RESTART_DELAY_SEC)} s — "
                        f"Ctrl-A to stop.[/]"
                    )
                    for _ in range(int(self.AUTO_RESTART_DELAY_SEC / 0.1)):
                        if not self._auto_running:
                            break
                        await asyncio.sleep(0.1)
                    if not self._auto_running:
                        break
                    if not await self._auto_start_new_game():
                        break
                    continue

                if g.state == PitchState.VERDICT:
                    # Verdict call in flight via _handle_negotiation_turn's
                    # auto-trigger — wait it out.
                    await asyncio.sleep(0.2)
                    continue

                # Wait for any in-flight call to settle.
                while self._busy and self._auto_running:
                    await asyncio.sleep(0.1)
                if not self._auto_running:
                    break

                await asyncio.sleep(0.6)
                if not self._auto_running:
                    break

                # Auto-pitcher generates the next pitch line.  We type
                # it char-by-char into the input field so the audience
                # sees it forming, then submit through the normal
                # negotiation handler.
                input_widget.value = ""
                buf = ""
                try:
                    async for chunk in self._pitcher.next_pitch(g.turns):
                        if not self._auto_running:
                            break
                        for ch in chunk:
                            if not self._auto_running:
                                break
                            buf += ch
                            input_widget.value = buf
                            await asyncio.sleep(0.012)
                except Exception as e:
                    chat.complete_streaming_response(
                        f"[red]Auto-pitcher error: {e}[/red]"
                    )
                    break
                if not self._auto_running:
                    break

                pitch = buf.strip().strip('"\'')
                if not pitch:
                    continue
                # Log the auto-pitcher's stats as its own row BEFORE the
                # judge call overwrites last_stats.
                self._log_request(
                    kind="pitcher",
                    turn=self._game.turn_count + 1,
                    player="(generating)",
                    response=pitch,
                )
                await asyncio.sleep(0.5)
                input_widget.value = ""
                await self._handle_negotiation_turn(pitch)
        finally:
            self._auto_running = False

    # ── Per-request telemetry ──────────────────────────────────────────────

    def _log_request(self, kind: str, turn: int, player: str, response: str) -> None:
        """Append the latest LLM call's stats to the per-request JSONL.

        Mirrors `app._log_request`.  Schema differences:
          - `q_num`           → `turn`            (negotiation turn number)
          - `question`        → `player`          (player's input or sentinel)
          - `response`        → judge / pitcher / verdict reply
        Other fields (TTFT, TPOT, ITL, TTLT, tokens, throughput,
        cache stats) match the 20Q schema for the stats panel.
        """
        s: StreamStats = self._llm.last_stats
        tpot_ms: float | None = None
        if s.ttlt_ms is not None and s.ttft_ms is not None and s.completion_tokens > 1:
            decode_ms = s.ttlt_ms - s.ttft_ms
            if decode_ms > 0:
                tpot_ms = decode_ms / max(1, s.completion_tokens - 1)
        cache_hit_pct: float | None = None
        if s.prompt_tokens:
            cache_hit_pct = (s.cached_tokens / s.prompt_tokens) * 100.0
        append_request_log(
            {
                "ts": time.time(),
                # Keep the 20Q field name for compatibility with the
                # existing stats-panel widget (renders `q_num` as Q#).
                "q_num": turn,
                "kind": kind,
                "question": player,
                "response": response,
                "ttft_ms": s.ttft_ms,
                "tpot_ms": tpot_ms,
                "itl_p95_ms": s.itl_p95_ms,
                "ttlt_ms": s.ttlt_ms,
                "prompt_tokens": s.prompt_tokens or None,
                "completion_tokens": s.completion_tokens or None,
                "cached_tokens": s.cached_tokens or None,
                "cache_hit_pct": cache_hit_pct,
                "input_tps": s.input_tps,
                "output_tps": s.output_tps,
            }
        )


def main() -> None:
    PitchGameApp().run()


if __name__ == "__main__":
    main()
