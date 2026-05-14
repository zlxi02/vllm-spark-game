"""Left panel: 20-questions game chat + reward at end."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.reactive import reactive
from textual.widget import Widget
from textual.widgets import Input, Label, RichLog, Static

from ..game import GameState, MAX_QUESTIONS, State
from ..prompts import CATEGORIES
from ..tiers import (
    PITCH_HAT_THRESHOLD,
    PITCH_MAX_SCORE,
    PITCH_STICKER_THRESHOLD,
    RewardTier,
    pitch_tier_for_score,
    pitch_tier_next_threshold,
)


class ChatPanel(Widget):
    """Left-hand chat panel: transcript + footer + input.

    Owns the visible game transcript. The app drives state transitions and
    pushes content here via the public `add_*` methods.
    """

    DEFAULT_CSS = """
    ChatPanel {
        layout: vertical;
        padding: 1 2;
        background: $background;
    }
    ChatPanel #transcript {
        height: 1fr;
        background: $boost;
        border: round $primary;
        padding: 1 2;
    }
    ChatPanel #footer {
        height: 3;
        margin-top: 1;
        padding: 0 1;
        background: $boost;
        border: round $primary 30%;
        content-align: center middle;
    }
    ChatPanel #input {
        margin-top: 1;
        border: round $accent;
    }
    ChatPanel #reward-banner {
        height: auto;
        margin: 1 0 1 0;
        padding: 1 2;
        border: heavy $accent;
        background: $boost;
        content-align: center middle;
        display: none;
    }
    ChatPanel #pitch-bar {
        height: auto;
        margin-top: 1;
        padding: 0 1;
        background: $boost;
        border: round $primary 30%;
        display: none;
    }
    """

    def compose(self) -> ComposeResult:
        yield RichLog(highlight=True, markup=True, id="transcript", wrap=True)
        yield Static("", id="reward-banner")
        yield Static("", id="pitch-bar")
        yield Static("Press [b]Ctrl-N[/b] to start a new game", id="footer")
        yield Input(placeholder="Type a yes/no question, or guess the secret…",
                    id="input", disabled=True)

    # ── Public API used by app.py ──────────────────────────────────────────

    def show_intro(self) -> None:
        log = self.query_one("#transcript", RichLog)
        log.clear()
        log.write("[b cyan]Welcome to 20 Questions with vLLM.[/b cyan]")
        log.write("")
        log.write("I'll think of a [b]secret[/b] from a category you pick.")
        log.write("You ask up to [b]20 yes/no questions[/b] and try to guess it.")
        log.write("Type [b yellow]/giveup[/b yellow] any time to forfeit and reveal the answer.")
        log.write("")
        log.write("[b]Pick a category by typing its number:[/b]")
        for i, (name, _hint) in enumerate(CATEGORIES, start=1):
            log.write(f"  [yellow]{i}[/yellow]. {name}")
        log.write("")
        n = len(CATEGORIES)
        self.query_one("#footer", Static).update(f"Type 1–{n} then Enter")
        self._enable_input(f"Type 1–{n} to pick a category…")

    def show_committing(self, category: str) -> None:
        log = self.query_one("#transcript", RichLog)
        log.write("")
        log.write(f"[dim]Category: [b]{category}[/b]. I'm thinking of one…[/dim]")
        self.query_one("#footer", Static).update(
            f"Picking a {category}…  (model is committing to its target)")
        self._disable_input()

    def show_target_committed(self, category: str) -> None:
        log = self.query_one("#transcript", RichLog)
        log.write(
            f"[b green]I've picked a {category}.[/b green] "
            f"Ask me yes/no questions, or guess the answer."
        )
        log.write("")
        self.query_one("#footer", Static).update(self._footer_str(GameState(category=category, state=State.ASK_QUESTIONS)))
        self._enable_input("Your question or guess… (e.g. 'Is it bigger than a breadbox?')")

    def add_user_message(self, text: str) -> None:
        log = self.query_one("#transcript", RichLog)
        log.write(f"[b yellow]You:[/b yellow] {text}")

    def begin_streaming_response(self) -> None:
        log = self.query_one("#transcript", RichLog)
        log.write("[b cyan]AI:[/b cyan] [dim]…[/dim]")
        # We rewrite the last line as tokens arrive
        self._streaming_buf = ""

    def append_response_token(self, token: str) -> None:
        log = self.query_one("#transcript", RichLog)
        # Replace the last "AI: …" placeholder line
        self._streaming_buf += token
        # Truncate the placeholder line, then re-emit
        # RichLog doesn't support in-place edit easily; cheap approach:
        # we maintain the running string and rewrite a single line tag.
        # Easier: write the partial buffer at the bottom; previous partials
        # accumulate visually. For a yes/no answer (≤12 tokens) this is fine.
        # We use a different strategy: print final answer atomically in
        # complete_streaming_response().
        pass

    def complete_streaming_response(self, full_text: str) -> None:
        log = self.query_one("#transcript", RichLog)
        log.write(f"[b cyan]AI:[/b cyan] {full_text}")

    def update_footer(self, g: GameState) -> None:
        self.query_one("#footer", Static).update(self._footer_str(g))

    def show_win(self, g: GameState, tier: RewardTier) -> None:
        log = self.query_one("#transcript", RichLog)
        log.write("")
        log.write(f"[b green]✓ You guessed it![/b green] The secret was [b]{g.target}[/b].")
        log.write(f"You took [b]{g.attempts}[/b] questions.")
        self._show_reward_banner(
            tier,
            f"YOU WIN — {tier.label.upper()}",
            f"You earned: [b]{tier.swag}[/b]\n"
            f"\n[dim]Show this screen to any Inferact employee to claim.[/dim]",
        )
        self.query_one("#footer", Static).update("Press [b]Ctrl-N[/b] for a new game.")
        self._disable_input()

    def show_lose(self, g: GameState, tier: RewardTier) -> None:
        log = self.query_one("#transcript", RichLog)
        log.write("")
        log.write(f"[b red]✗ Out of questions![/b red] The secret was [b]{g.target}[/b].")
        self._show_reward_banner(
            tier,
            "NICE TRY",
            f"Consolation prize: [b]{tier.swag}[/b]\n"
            f"\n[dim]Show this screen to any Inferact employee to claim.[/dim]",
        )
        self.query_one("#footer", Static).update("Press [b]Ctrl-N[/b] for a new game.")
        self._disable_input()

    def hide_reward_banner(self) -> None:
        self.query_one("#reward-banner", Static).display = False

    # ── Pitch game (The Merch Negotiation) ─────────────────────────────

    def show_pitch_intro(self) -> None:
        """Welcome screen for the pitch-game variant."""
        log = self.query_one("#transcript", RichLog)
        log.clear()
        log.write("[b cyan]The Merch Negotiation.[/b cyan]")
        log.write("")
        log.write("You walk up to the merch table.  The keeper looks tired.")
        log.write("Your job: [b]convince them you deserve swag[/b]  "
                  "— sticker, hat, or the prize [b cyan]water bottle[/b cyan].")
        log.write("")
        log.write(f"Every line nudges the keeper's mood (the bar below).")
        log.write(f"  • [blue]≥ {PITCH_STICKER_THRESHOLD}[/blue]  unlocks a [b]sticker[/b]")
        log.write(f"  • [cyan]≥ {PITCH_HAT_THRESHOLD}[/cyan]  unlocks a [b]hat[/b]")
        log.write(f"  • [b bright_cyan]= {PITCH_MAX_SCORE}[/b bright_cyan]  auto-awards the [b]water bottle[/b]")
        log.write("")
        log.write("Type [b yellow]/verdict[/b yellow] to stop and take the current tier, "
                  "or [b yellow]/giveup[/b yellow] for the consolation sticker.")
        log.write("")
        self.query_one("#footer", Static).update(
            "Turn [b]1[/b] / 8    |    /verdict to end early  ·  /giveup to concede"
        )
        self.show_pitch_bar(0)
        self._enable_input("Make your case…")

    # ── Pitch-game mood bar ───────────────────────────────────────────

    _PITCH_BAR_WIDTH: int = 40

    def show_pitch_bar(self, score: int = 0) -> None:
        """Reveal the keeper-mood bar and render the current score."""
        self.query_one("#pitch-bar", Static).display = True
        self.update_pitch_bar(score)

    def hide_pitch_bar(self) -> None:
        self.query_one("#pitch-bar", Static).display = False

    def update_pitch_bar(self, score: int) -> None:
        """Re-render the ASCII mood bar for `score` in [0, PITCH_MAX_SCORE].

        Layout (1 widget, 3 lines tall):
            Keeper mood:  ████████░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░  42 / 100
                          ↑sticker(33)        ↑hat(66)       ↑water(100)
            Currently: STICKER  ·  24 more to unlock HAT
        """
        score = max(0, min(PITCH_MAX_SCORE, int(score)))
        w = self._PITCH_BAR_WIDTH
        filled = round(w * score / PITCH_MAX_SCORE)

        # Compute marker positions on the same column scale as the bar.
        sticker_col = round(w * PITCH_STICKER_THRESHOLD / PITCH_MAX_SCORE)
        hat_col = round(w * PITCH_HAT_THRESHOLD / PITCH_MAX_SCORE)

        # Bar fill, colored by current tier (cyan as it rises through
        # the tiers).  Use Rich markup; the widget has markup=True via
        # Static default.
        cur_tier = pitch_tier_for_score(score)
        if cur_tier.code_prefix == "WATER":
            fill_color = "bright_cyan"
        elif cur_tier.code_prefix == "HAT":
            fill_color = "cyan"
        elif cur_tier.code_prefix == "STICKER":
            fill_color = "blue"
        else:
            fill_color = "grey50"
        bar = (
            f"[{fill_color}]"
            + ("█" * filled)
            + "[/]"
            + ("░" * (w - filled))
        )

        # Tick row aligned with the bar's columns.
        tick_chars = [" "] * w
        if 0 <= sticker_col < w:
            tick_chars[sticker_col] = "│"
        if 0 <= hat_col < w:
            tick_chars[hat_col] = "│"
        if 0 <= w - 1 < w:
            tick_chars[w - 1] = "│"
        ticks = "[dim]" + "".join(tick_chars) + "[/]"

        nxt = pitch_tier_next_threshold(score)
        tier_color = cur_tier.color
        if nxt is None:
            sub = f"[b {tier_color}]MAX — top prize unlocked![/]"
        else:
            need, target = nxt
            sub = (
                f"Currently: [b {tier_color}]{cur_tier.swag.upper()}[/]   ·   "
                f"[dim]{need} more to unlock {target.swag}[/]"
            )

        # One-liner reference guide so the player always knows what each
        # threshold gives them.
        guide = (
            f"[dim]{PITCH_STICKER_THRESHOLD} → sticker  ·  "
            f"{PITCH_HAT_THRESHOLD} → hat  ·  "
            f"{PITCH_MAX_SCORE} → tote / water bottle[/]"
        )

        self.query_one("#pitch-bar", Static).update(
            f"Keeper mood   {bar}  [b]{score:3d}[/] / {PITCH_MAX_SCORE}\n"
            f"              {ticks}\n"
            f"              {guide}\n"
            f"              {sub}"
        )

    def update_pitch_footer(self, turn_count: int, max_turns: int) -> None:
        """Refresh the pitch-game footer counter between turns."""
        next_turn = min(turn_count + 1, max_turns)
        self.query_one("#footer", Static).update(
            f"Turn [b]{next_turn}[/b] / {max_turns}    |    "
            f"/verdict to end early  ·  /giveup to concede"
        )

    def show_pitch_thinking(self) -> None:
        """Indicate the verdict call is in flight."""
        self.query_one("#footer", Static).update(
            "[dim]The keeper considers your pitch…[/dim]"
        )
        self._disable_input()

    def show_pitch_result(
        self,
        tier: RewardTier,
        reason: str,
        reward_code: str,
        *,
        conceded: bool = False,
    ) -> None:
        """Terminal banner for an AWARDED or CONCEDED pitch game.

        Mirrors show_win / show_lose for the 20Q game but uses the
        pitch verdict's `reason` string instead of a question count.
        """
        log = self.query_one("#transcript", RichLog)
        log.write("")
        if conceded:
            log.write("[b red]✗ You conceded.[/b red]")
            headline = "NICE TRY"
        elif tier.code_prefix == "TRIED":
            log.write("[b red]✗ Pitch rejected.[/b red]")
            headline = "NICE TRY"
        else:
            log.write(f"[b green]✓ Pitch accepted.[/b green]  "
                      f"The keeper grants you a [b]{tier.swag}[/b].")
            headline = f"YOU WIN — {tier.label.upper()}"
        if reason:
            log.write(f"[dim italic]{reason}[/dim italic]")
        self._show_reward_banner(
            tier,
            headline,
            f"You earned: [b]{tier.swag}[/b]\n"
            f"\n[dim]Show this screen to any Inferact employee to claim.[/dim]",
        )
        self.query_one("#footer", Static).update(
            "Press [b]Ctrl-N[/b] for a new game."
        )
        self._disable_input()

    # ── Internal helpers ───────────────────────────────────────────────────

    def _show_reward_banner(self, tier: RewardTier, headline: str, body: str) -> None:
        banner = self.query_one("#reward-banner", Static)
        banner.update(
            f"[b {tier.color}]{headline}[/b {tier.color}]\n\n{body}"
        )
        banner.display = True

    def _footer_str(self, g: GameState) -> str:
        return (
            f"Question  [b]{g.attempts + 1}[/b] / {MAX_QUESTIONS}    "
            f"|    Asked: {g.attempts}"
        )

    def _enable_input(self, placeholder: str) -> None:
        inp = self.query_one("#input", Input)
        inp.placeholder = placeholder
        inp.disabled = False
        inp.value = ""
        inp.focus()

    def _disable_input(self) -> None:
        inp = self.query_one("#input", Input)
        inp.disabled = True
        inp.value = ""
