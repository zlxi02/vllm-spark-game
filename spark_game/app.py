"""Entry point: Textual App for the 20 Questions game.

Layout: full-width chat panel.  Live vLLM telemetry runs as a separate
process — see `spark_game/stats_app.py`.  Run them in two terminal panes
side-by-side.

Key bindings:
    Ctrl-N    → start a new game
    Ctrl-A    → toggle auto-run (LLM agent asks the questions)
    Ctrl-Q    → quit
    /giveup   → typed in the input field — forfeit the game
    /hint     → ask for a vague clue (costs 2 questions)
"""

from __future__ import annotations

import asyncio
import random
import time
from typing import Optional

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Footer, Header, Input

from .auto_player import AutoPlayer
from .game import (
    GameState, MAX_QUESTIONS, State, append_request_log, give_up,
    log_game_start, record_hint, record_judge_turn, reset, reward_tier,
)
from .llm import LLM, StreamStats
from .content import pick_animal, pick_food, pick_tech_company
from .prompts import CATEGORIES
from .widgets.chat_panel import ChatPanel


class SparkGameApp(App):
    """20 Questions on the DGX Spark."""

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
        # `priority=True` keeps these bindings visible in the Footer and
        # active even when the Input widget is focused — Textual's Input
        # binds Ctrl-A to "cursor to start" and Ctrl-N to "next line"
        # by Emacs convention, which would otherwise shadow ours.
        Binding("ctrl+n", "new_game", "New game", show=True, priority=True),
        Binding("ctrl+a", "toggle_auto", "Auto-run", show=True, priority=True),
        Binding("ctrl+q", "quit", "Quit", show=True, priority=True),
    ]

    TITLE = "Welcome to 20 Questions with vLLM"

    def __init__(self) -> None:
        super().__init__()
        self._llm = LLM()
        self._game: GameState = reset()
        self._busy: bool = False  # locks input while LLM call in flight
        # Auto-run mode: an LLM agent generates questions; toggled by
        # Ctrl-A.  `_auto_running` is the cooperative-cancel flag the
        # loop polls between iterations / chunks.
        self._auto_player = AutoPlayer(self._llm)
        self._auto_running: bool = False
        self._auto_task: asyncio.Task | None = None

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield ChatPanel(id="chat")
        yield Footer()

    async def on_mount(self) -> None:
        # Pre-warm vLLM in the background so the first user request isn't cold.
        asyncio.create_task(self._llm.warmup())
        chat = self.query_one(ChatPanel)
        chat.show_intro()
        # Mark a fresh game boundary so the stats panel resets its
        # recent-requests list from any prior session.
        log_game_start()

    # ── Bindings ───────────────────────────────────────────────────────────

    async def action_new_game(self) -> None:
        await self._stop_auto()
        self._game = reset()
        chat = self.query_one(ChatPanel)
        chat.hide_reward_banner()
        chat.show_intro()
        log_game_start()

    async def action_quit(self) -> None:
        await self._stop_auto()
        await self._teardown()
        self.exit()

    async def action_toggle_auto(self) -> None:
        """Ctrl-A: start or stop the LLM-asker auto-run loop."""
        chat = self.query_one(ChatPanel)
        if self._auto_running:
            await self._stop_auto()
            chat.complete_streaming_response(
                "[dim italic]auto-run paused — type your own question, or "
                "Ctrl-A to resume[/]"
            )
            return
        if self._game.state != State.ASK_QUESTIONS:
            chat.complete_streaming_response(
                "Pick a category first — auto-run only works during questioning."
            )
            return
        # Don't restart if a prior loop is still winding down.
        if self._auto_task is not None and not self._auto_task.done():
            return
        chat.complete_streaming_response(
            "[dim italic]auto-run started — Ctrl-A to stop[/]"
        )
        self._auto_running = True
        self._auto_task = asyncio.create_task(self._auto_run_loop())

    async def _stop_auto(self) -> None:
        """Set the cancel flag and wait for the loop to wind down."""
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

    # ── Input handler — drives the state machine ───────────────────────────

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if self._busy:
            return
        text = (event.value or "").strip()
        # Always clear the input field after submit, regardless of outcome.
        event.input.value = ""
        if not text:
            return

        chat = self.query_one(ChatPanel)
        g = self._game

        # Slash commands work in any active state.
        if text.lower() in ("/giveup", "/forfeit", "/quit-game"):
            await self._handle_giveup()
            return
        if text.lower() in ("/hint", "/clue"):
            await self._handle_hint()
            return

        # Phase 1: pick category by number
        if g.state == State.INTRO:
            await self._handle_category_pick(text)
            return

        # Phase 2: gameplay (questions / guesses)
        if g.state == State.ASK_QUESTIONS:
            await self._handle_question(text)
            return

        # Otherwise: ignore (we should have disabled input)

    # ── Helpers ────────────────────────────────────────────────────────────

    async def _handle_category_pick(self, text: str) -> None:
        chat = self.query_one(ChatPanel)
        try:
            n = int(text)
            if not 1 <= n <= len(CATEGORIES):
                raise ValueError
        except ValueError:
            chat.add_user_message(text)
            chat.complete_streaming_response(
                f"Please enter a number 1–{len(CATEGORIES)}."
            )
            return

        category, hint = CATEGORIES[n - 1]
        self._game.category = category
        self._game.state = State.COMMIT_TARGET

        chat.add_user_message(f"{n} ({category})")
        chat.show_committing(category)
        self._busy = True

        try:
            # All targets come from curated lists so the judge has reliable
            # facts to answer from (and Inferact.ai gets a 5% home-team bias).
            if category == "Tech Company":
                target = pick_tech_company()
            elif category == "Animal":
                target = pick_animal()
            elif category == "Food":
                target = pick_food()
            else:
                target = await self._llm.pick_target(category, hint)
            if not target:
                chat.complete_streaming_response(
                    "[red]Couldn't pick a target. Try again with Ctrl-N.[/red]"
                )
                self._busy = False
                return
            self._game.target = target
            self._game.state = State.ASK_QUESTIONS
            chat.show_target_committed(category)
        except Exception as e:
            chat.complete_streaming_response(f"[red]Error from model: {e}[/red]")
        finally:
            self._busy = False

    async def _handle_giveup(self) -> None:
        chat = self.query_one(ChatPanel)
        g = self._game
        if g.state not in (State.ASK_QUESTIONS, State.COMMIT_TARGET):
            chat.complete_streaming_response(
                "Nothing to give up on yet — pick a category first."
            )
            return
        chat.add_user_message("/giveup")
        give_up(g)
        chat.show_lose(g, reward_tier(g))

    async def _handle_question(self, text: str) -> None:
        chat = self.query_one(ChatPanel)
        g = self._game
        chat.add_user_message(text)
        self._busy = True

        try:
            buf = ""
            async for chunk in self._llm.judge(g.target, text, g.category):
                buf += chunk
            full = buf.strip() or "I don't know"
            full = self._sanitize_judge_reply(full)
            # Safety net: if the player's question contains the secret
            # target as a recognizable word/phrase but the judge only
            # said bare "Yes" / "No", upgrade to "Guess: yes/no" so the
            # win actually triggers.  The prompt asks the model to do
            # this, but it's the kind of thing models flake on (e.g.
            # "Samsung Electronics" answered as "Yes" instead of
            # "Guess: yes" when the secret is "Samsung").
            full = self._maybe_upgrade_to_guess(text, g.target, full)
            chat.complete_streaming_response(full)
            # Non-yes/no instructional response: don't count as a turn so
            # the player isn't penalized for asking the wrong format.
            counted = full != self.NON_YESNO_REPLY
            if counted:
                record_judge_turn(g, text, full)
            chat.update_footer(g)
            # Write per-request telemetry whether or not the turn counted —
            # the inference happened either way and the stats panel should
            # reflect it.  Classify as "guess" if the sanitized reply is a
            # Guess: line, else "judge" (the role that answered; the asker
            # role is what *generated* the question on the prior row).
            kind = "guess" if full.lower().startswith("guess:") else "judge"
            self._log_request(kind=kind, q_num=g.attempts, question=text, response=full)
        except Exception as e:
            chat.complete_streaming_response(f"[red]Model error: {e}[/red]")
            return
        finally:
            self._busy = False

        if g.state == State.WIN:
            chat.show_win(g, reward_tier(g))
        elif g.state == State.LOSE:
            chat.show_lose(g, reward_tier(g))

    async def _handle_hint(self) -> None:
        chat = self.query_one(ChatPanel)
        g = self._game
        if g.state != State.ASK_QUESTIONS:
            chat.complete_streaming_response(
                "Pick a category first — no game in progress."
            )
            return
        # Hint costs 2.  Refuse if buying one would leave the player with
        # no room to actually use the clue (i.e. attempts would reach or
        # exceed the budget after spending).
        if g.attempts + 2 >= MAX_QUESTIONS:
            chat.complete_streaming_response(
                f"Not enough questions left for a hint "
                f"({MAX_QUESTIONS - g.attempts} remaining, hints cost 2)."
            )
            return

        chat.add_user_message("/hint")
        self._busy = True
        try:
            buf = ""
            async for chunk in self._llm.hint(g.target, g.category):
                buf += chunk
            hint_text = buf.strip().rstrip('"\'”')
            chat.complete_streaming_response(
                f"[i yellow]Hint (–2 questions):[/i yellow] {hint_text}"
            )
            record_hint(g, hint_text)
            chat.update_footer(g)
            self._log_request(kind="hint", q_num=g.attempts, question="/hint", response=hint_text)
        except Exception as e:
            chat.complete_streaming_response(f"[red]Model error: {e}[/red]")
            return
        finally:
            self._busy = False

        if g.state == State.LOSE:
            chat.show_lose(g, reward_tier(g))

    def _log_request(self, kind: str, q_num: int, question: str, response: str) -> None:
        """Append the latest LLM call's stats to the per-request log."""
        s: StreamStats = self._llm.last_stats
        # TPOT: mean ms per output token across decode.
        tpot_ms: float | None = None
        if s.ttlt_ms is not None and s.ttft_ms is not None and s.completion_tokens > 1:
            decode_ms = s.ttlt_ms - s.ttft_ms
            if decode_ms > 0:
                # decode_ms covers (completion_tokens - 1) inter-token gaps + the
                # last token's emit time; mean-ms-per-token is a fine summary.
                tpot_ms = decode_ms / max(1, s.completion_tokens - 1)
        # Prefix-cache hit rate: only meaningful when prefix caching
        # is enabled on the vLLM server.  Reported per-request via
        # `usage.prompt_tokens_details.cached_tokens`.
        cache_hit_pct: float | None = None
        if s.prompt_tokens:
            cache_hit_pct = (s.cached_tokens / s.prompt_tokens) * 100.0
        append_request_log(
            {
                "ts": time.time(),
                "q_num": q_num,
                "kind": kind,
                "question": question,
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

    NON_YESNO_REPLY = "I can only answer yes or no questions."

    @classmethod
    def _maybe_upgrade_to_guess(cls, question: str, target: str, reply: str) -> str:
        """If the question names the secret, upgrade bare Yes/No to a Guess.

        The judge prompt asks for "Guess: yes" when the player names the
        secret literally, but the model sometimes returns plain "Yes"
        (especially for corporate suffixes like "Samsung Electronics"
        for secret "Samsung").  This is the deterministic safety net.

        Match logic — any of these counts as "naming the secret":
          1. Word-bounded match of the full target string in the question.
          2. Compact-form substring match (strip all non-alphanumerics
             from both sides) — catches "HuggingFace" for "Hugging Face"
             or "inferactai" for "Inferact.ai".
          3. Word-bounded match of the *longest* meaningful token of
             the target (≥ 4 chars) — catches "Inferact" for
             "Inferact.ai" without the suffix.
        """
        import re
        if not target or not question:
            return reply
        # Only upgrade simple Yes/No replies — don't touch Guess:/Sometimes/etc.
        low = reply.strip().lower()
        if not (low == "yes" or low == "no" or low.startswith("yes ") or low.startswith("no ")):
            return reply

        q_low = question.lower()
        t_low = target.lower()

        # Rule 1: word-bounded full target.
        if re.search(rf"\b{re.escape(t_low)}\b", q_low):
            return f"Guess: {'yes' if low.startswith('yes') else 'no'}"

        # Rule 2: compact-form substring (drop spaces/punctuation).
        q_compact = re.sub(r"[^a-z0-9]", "", q_low)
        t_compact = re.sub(r"[^a-z0-9]", "", t_low)
        if len(t_compact) >= 4 and t_compact in q_compact:
            return f"Guess: {'yes' if low.startswith('yes') else 'no'}"

        # Rule 3: longest meaningful word in the target.
        tokens = re.findall(r"[a-z0-9]+", t_low)
        candidates = [w for w in tokens if len(w) >= 4]
        if candidates:
            longest = max(candidates, key=len)
            if re.search(rf"\b{longest}\b", q_low):
                return f"Guess: {'yes' if low.startswith('yes') else 'no'}"

        return reply

    @classmethod
    def _sanitize_judge_reply(cls, text: str) -> str:
        """Coerce model output into a clean canonical answer.

        Allowed shapes:
          Yes / No                                 (bare, mandatory)
          Sometimes [— <reason>]                   (optional reason)
          I don't know [— <reason>]                (optional reason)
          I can only answer yes or no questions.   (canned)
          Guess: yes / Guess: no
        """
        s = text.strip()
        low = s.lower()

        if low.startswith("guess:"):
            yes = " yes" in (" " + low) and "no" not in low.split(":", 1)[1].split()[:1] \
                if False else "yes" in low and not low.endswith("no")
            # robust: check for the literal word right after "guess:"
            tail = low.split(":", 1)[1].strip()
            yes = tail.startswith("yes")
            return f"Guess: {'yes' if yes else 'no'}"

        # Non-yes/no signal — match permissively
        if any(p in low for p in (
            "i can only answer yes or no",
            "only answer yes/no",
            "not a yes/no",
            "not a yes or no",
            "open-ended",
        )):
            return cls.NON_YESNO_REPLY

        # Bare Yes/No should be returned as-is, no reason allowed
        if low.startswith("yes"):
            return "Yes"
        if low.startswith("no"):
            return "No"

        # Sometimes / I don't know — preserve a brief reason if present
        for prefix, canon in (
            ("sometimes", "Sometimes"),
            ("i don't know", "I don't know"),
            ("i don’t know", "I don't know"),     # curly apostrophe
            ("i dont know", "I don't know"),
        ):
            if low.startswith(prefix):
                rest = s[len(prefix):].lstrip(" ,.:—-")
                # Keep the first sentence only, trim length.
                if rest:
                    rest = rest.split(". ")[0].strip().rstrip(".")
                    if len(rest) > 140:
                        rest = rest[:140].rsplit(" ", 1)[0] + "…"
                    return f"{canon} — {rest}" if rest else canon
                return canon

        # Fallback — couldn't classify; return original text trimmed
        return s.rstrip(". ") or "I don't know"

    AUTO_RESTART_DELAY_SEC: float = 5.0

    async def _auto_start_new_game(self) -> bool:
        """Auto-mode: reset state, pick a random category, commit a target.

        Mirrors what `action_new_game` + a player picking a category
        would do, but headless — no human input required.  Returns
        True on success, False if auto-run was cancelled mid-flow
        or the picker errored.
        """
        chat = self.query_one(ChatPanel)
        self._game = reset()
        chat.hide_reward_banner()
        chat.show_intro()
        log_game_start()

        # Brief pause so the intro is visible to spectators before the
        # auto-picker fires.
        await asyncio.sleep(0.6)
        if not self._auto_running:
            return False

        # Random category from the curated list.
        n = random.randint(1, len(CATEGORIES))
        category, hint = CATEGORIES[n - 1]
        self._game.category = category
        self._game.state = State.COMMIT_TARGET
        chat.add_user_message(f"{n} ({category})")
        chat.show_committing(category)

        try:
            if category == "Tech Company":
                target = pick_tech_company()
            elif category == "Animal":
                target = pick_animal()
            elif category == "Food":
                target = pick_food()
            else:
                target = await self._llm.pick_target(category, hint)
        except Exception as e:
            chat.complete_streaming_response(f"[red]Auto pick error: {e}[/red]")
            return False
        if not target:
            chat.complete_streaming_response(
                "[red]Auto pick returned an empty target — stopping.[/red]"
            )
            return False

        self._game.target = target
        self._game.state = State.ASK_QUESTIONS
        chat.show_target_committed(category)
        return True

    async def _auto_run_loop(self) -> None:
        """Drive the asker agent: type a question, submit, repeat.

        Runs until `self._auto_running` becomes False.  At the end of
        a game (WIN/LOSE) we pause AUTO_RESTART_DELAY_SEC then start a
        fresh game with a random category — so auto-mode becomes a
        self-sustaining demo loop.  Cooperative cancellation only:
        every wait checkpoint and every chunk/char checks the flag, so
        Ctrl-A always lands cleanly between operations.
        """
        try:
            input_widget = self.query_one("#input", Input)
            chat = self.query_one(ChatPanel)
            while self._auto_running:
                g = self._game

                # Game ended — auto-restart after a short delay.
                if g.is_terminal:
                    chat.complete_streaming_response(
                        f"[dim italic]Auto-restarting in "
                        f"{int(self.AUTO_RESTART_DELAY_SEC)} s — "
                        f"Ctrl-A to stop.[/]"
                    )
                    # Sleep in small slices so Ctrl-A is responsive.
                    slices = int(self.AUTO_RESTART_DELAY_SEC / 0.1)
                    for _ in range(slices):
                        if not self._auto_running:
                            break
                        await asyncio.sleep(0.1)
                    if not self._auto_running:
                        break
                    if not await self._auto_start_new_game():
                        break
                    continue

                # Not yet in ASK_QUESTIONS (e.g. mid-COMMIT_TARGET) —
                # wait a tick and re-check.
                if g.state != State.ASK_QUESTIONS:
                    await asyncio.sleep(0.2)
                    continue

                # Wait for any in-flight inference (e.g. user just
                # submitted a question manually) to settle before we
                # start typing the next one.
                while self._busy and self._auto_running:
                    await asyncio.sleep(0.1)
                if not self._auto_running:
                    break

                # Brief pause so consecutive turns don't blur together.
                await asyncio.sleep(0.6)
                if not self._auto_running:
                    break

                # Stream the asker's question into the input field. We
                # smooth chunk arrival into per-char typing so the
                # animation feels natural rather than chunky.
                input_widget.value = ""
                buf = ""
                try:
                    async for chunk in self._auto_player.next_question(
                        g.category, g.turns
                    ):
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
                        f"[red]Auto-asker error: {e}[/red]"
                    )
                    break
                if not self._auto_running:
                    break

                question = buf.strip().strip('"\'')
                if not question:
                    continue
                # Log the asker's inference as its own JSONL entry
                # BEFORE _handle_question resets last_stats for the
                # judge call.  Two rows per auto-turn — clearer
                # provenance in the request panel and accurate
                # per-call metrics (asker prompt is ~200 tokens,
                # judge prompt is ~2000+).
                self._log_request(
                    kind="asker",
                    q_num=self._game.attempts + 1,
                    question="(generating Q)",
                    response=question,
                )
                # Hold the typed question on screen for a beat so the
                # audience can read it before it goes into the judge.
                await asyncio.sleep(0.5)
                input_widget.value = ""

                # Hand off to the normal question handler.  It sets
                # self._busy, records the turn, and writes its own
                # JSONL entry with kind="question"/"guess".
                await self._handle_question(question)
        finally:
            # Always clear the flag so a stuck loop doesn't strand the
            # UI in "auto" state.
            self._auto_running = False

    async def _teardown(self) -> None:
        # No telemetry pollers here — those live in stats_app.
        pass


def main() -> None:
    SparkGameApp().run()


if __name__ == "__main__":
    main()
