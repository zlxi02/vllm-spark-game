"""20 Questions state machine. Pure Python, no UI or LLM calls.

The state machine is driven externally — `app.py` advances states based on
events (user input, LLM responses, key bindings).
"""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Any

from .tiers import RewardTier, reward_for_attempts


MAX_QUESTIONS = 20
REDEMPTION_LOG = Path.home() / "vllm-spark-game" / "redemptions.log"
# Append-only per-request telemetry log. Game writes one JSON line per
# completed inference (judge or hint); stats_app tails it.
REQUESTS_LOG = Path.home() / "vllm-spark-game" / "requests.jsonl"


class State(Enum):
    INTRO = auto()
    PICK_CATEGORY = auto()
    COMMIT_TARGET = auto()       # transient: spinning while LLM picks
    ASK_QUESTIONS = auto()
    WIN = auto()
    LOSE = auto()


@dataclass
class Turn:
    """One question/answer exchange (or one /hint usage)."""
    user: str
    judge: str            # "Yes" / "No" / "Sometimes" / "I don't know" / "Guess: yes" / "Guess: no" / hint text
    is_guess: bool        # whether classified as a guess
    is_hint: bool = False # /hint usage; costs 2 attempts instead of 1
    timestamp: float = field(default_factory=time.time)


@dataclass
class GameState:
    state: State = State.INTRO
    category: str = ""
    target: str = ""           # secret — NEVER user-visible during play
    turns: list[Turn] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    reward_code: str | None = None

    @property
    def attempts(self) -> int:
        """Total questions-budget the player has spent.

        Each ordinary turn (yes/no question, guess) costs 1.  Each
        /hint usage costs 2 — that's the price for getting a clue.
        """
        return sum(2 if t.is_hint else 1 for t in self.turns)

    @property
    def is_active(self) -> bool:
        return self.state not in (State.WIN, State.LOSE)

    @property
    def is_terminal(self) -> bool:
        return self.state in (State.WIN, State.LOSE)


def make_redemption_code(prefix: str) -> str:
    """Return a code like LEGEND-A4F2 (4 hex chars, uppercase)."""
    suffix = secrets.token_hex(2).upper()
    return f"{prefix}-{suffix}"


def record_judge_turn(g: GameState, user_msg: str, judge_reply: str) -> None:
    """Add a turn and advance state if it's a winning guess.

    judge_reply must be one of:
      Yes / No / Sometimes / I don't know / Guess: yes / Guess: no
    """
    is_guess = judge_reply.lower().startswith("guess:")
    g.turns.append(Turn(user=user_msg, judge=judge_reply, is_guess=is_guess))

    if is_guess and judge_reply.lower().endswith("yes"):
        g.state = State.WIN
        g.ended_at = time.time()
        _log_redemption(g)
    elif g.attempts >= MAX_QUESTIONS:
        g.state = State.LOSE
        g.ended_at = time.time()
        _log_redemption(g)


def reward_tier(g: GameState) -> RewardTier:
    return reward_for_attempts(g.attempts, won=g.state == State.WIN)


def _log_redemption(g: GameState) -> None:
    """Append-only log of game outcomes for staff verification.

    Writes one line per game: ISO timestamp, win/lose, attempts, code, target.
    The target is recorded so staff can sanity-check disputed games.
    """
    tier = reward_tier(g)
    g.reward_code = make_redemption_code(tier.code_prefix)
    REDEMPTION_LOG.parent.mkdir(parents=True, exist_ok=True)
    iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(g.ended_at or time.time()))
    line = (
        f"{iso}\t"
        f"{'WIN' if g.state == State.WIN else 'LOSE'}\t"
        f"attempts={g.attempts}\t"
        f"tier={tier.label}\t"
        f"code={g.reward_code}\t"
        f"category={g.category}\t"
        f"target={g.target}\n"
    )
    with REDEMPTION_LOG.open("a", encoding="utf-8") as f:
        f.write(line)


def reset() -> GameState:
    """Brand-new game. Caller picks category + commits target via LLM."""
    return GameState()


def give_up(g: GameState) -> None:
    """Player forfeits. End the game in LOSE state, log redemption."""
    if g.is_terminal:
        return
    g.state = State.LOSE
    g.ended_at = time.time()
    _log_redemption(g)


def record_hint(g: GameState, hint_text: str) -> None:
    """Record a /hint usage. Costs 2 attempts. May end the game.

    Caller is responsible for checking `g.attempts + 2 <= MAX_QUESTIONS`
    before allowing the hint; this function only records what happened.
    """
    g.turns.append(Turn(user="/hint", judge=hint_text, is_guess=False, is_hint=True))
    if g.attempts >= MAX_QUESTIONS:
        g.state = State.LOSE
        g.ended_at = time.time()
        _log_redemption(g)


def append_request_log(entry: dict[str, Any]) -> None:
    """Append a single per-request telemetry entry to the JSONL log.

    Schema (all numeric fields may be None if not measured):
        ts, q_num, kind ('question'|'hint'|'guess'|'game_start'),
        question, response, ttft_ms, tpot_ms, itl_p95_ms, ttlt_ms,
        prompt_tokens, completion_tokens, input_tps, output_tps.

    `kind == "game_start"` is a sentinel marker the stats panel uses
    to reset its display between games.

    Best-effort: any error (disk full, permission, etc.) is swallowed
    so a telemetry hiccup never kills the game.
    """
    try:
        REQUESTS_LOG.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, separators=(",", ":")) + "\n"
        with REQUESTS_LOG.open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def log_game_start() -> None:
    """Write a `game_start` sentinel to the request log.

    The stats panel watches for these and clears its visible request
    list whenever it sees one — so a new game starts the panel fresh.
    The file itself stays a complete append-only history across games.
    """
    append_request_log({"ts": time.time(), "kind": "game_start"})
