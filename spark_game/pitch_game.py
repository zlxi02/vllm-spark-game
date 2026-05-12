"""State machine for "The Merch Negotiation" — the pitch-game variant.

The player tries to convince an LLM judge to award them merch from the
existing TOTE / MUG / HAT / STICKER pool.  This module is the small
pure-Python core; UI lives in `pitch_app.py`, prompts in `prompts.py`,
LLM calls in `llm.py`.

Kept deliberately separate from `game.py` (which models the 20-Questions
game) — the state shapes are different enough that sharing one
GameState dataclass would just dilute both.  The two games do share
the redemption-log file and the request-log JSONL.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any

# Reuse the shared logging path + helpers from the 20Q game module.
# The redemption log gets entries from BOTH games — each row carries a
# `game=` field so staff can filter.
from .game import REDEMPTION_LOG, make_redemption_code
from .prompts import (
    LOSE_TIER,
    PITCH_MAX_SCORE,
    RewardTier,
    pitch_tier_for_score,
)


MAX_PITCH_TURNS: int = 8


class PitchState(Enum):
    INTRO = auto()
    NEGOTIATING = auto()
    VERDICT = auto()       # transient: verdict call is in flight
    AWARDED = auto()       # terminal — tier assigned
    CONCEDED = auto()      # terminal — player /giveup'd


@dataclass
class PitchTurn:
    """One round of negotiation: player line + judge reply."""
    user: str
    judge: str
    timestamp: float = field(default_factory=time.time)


@dataclass
class PitchGameState:
    state: PitchState = PitchState.INTRO
    turns: list[PitchTurn] = field(default_factory=list)
    # Convinced meter, range [0, PITCH_MAX_SCORE].  Updated each turn
    # by the per-turn SCORE delta from the keeper's judge call; tier
    # at game-end is determined from this value via
    # `pitch_tier_for_score`.
    score: int = 0
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    # Set when the game ends (AWARDED or CONCEDED).
    awarded_tier: RewardTier | None = None
    verdict_reason: str = ""
    reward_code: str | None = None

    @property
    def turn_count(self) -> int:
        return len(self.turns)

    @property
    def is_terminal(self) -> bool:
        return self.state in (PitchState.AWARDED, PitchState.CONCEDED)

    @property
    def is_active(self) -> bool:
        return self.state in (PitchState.INTRO, PitchState.NEGOTIATING, PitchState.VERDICT)

    @property
    def current_tier(self) -> RewardTier:
        """The tier the player would receive if the game ended now."""
        return pitch_tier_for_score(self.score)


def reset() -> PitchGameState:
    """Brand-new game, ready for the player's opening pitch."""
    return PitchGameState(state=PitchState.NEGOTIATING)


def record_pitch_turn(g: PitchGameState, user_msg: str, judge_reply: str) -> None:
    """Append one negotiation turn.  Caller decides what to do when
    the turn count reaches MAX_PITCH_TURNS (typically: auto-verdict)."""
    g.turns.append(PitchTurn(user=user_msg, judge=judge_reply))


def apply_score_delta(g: PitchGameState, delta: int) -> int:
    """Update g.score by delta, clamped to [0, PITCH_MAX_SCORE].

    Returns the new score.  Caller is responsible for checking
    end-of-game conditions (score == PITCH_MAX_SCORE -> auto-award).
    """
    g.score = max(0, min(PITCH_MAX_SCORE, g.score + int(delta)))
    return g.score


def record_verdict(g: PitchGameState, tier: RewardTier, reason: str) -> None:
    """Finalize the game with a tier + human-readable reason."""
    g.awarded_tier = tier
    g.verdict_reason = reason
    g.state = PitchState.AWARDED
    g.ended_at = time.time()
    _log_pitch_redemption(g)


def concede(g: PitchGameState) -> None:
    """Player gave up — TRIED tier consolation, terminate immediately."""
    if g.is_terminal:
        return
    g.awarded_tier = LOSE_TIER
    g.verdict_reason = "Player conceded."
    g.state = PitchState.CONCEDED
    g.ended_at = time.time()
    _log_pitch_redemption(g)


def _log_pitch_redemption(g: PitchGameState) -> None:
    """Append one tab-separated row to the shared redemption log.

    Includes `game=pitch` so staff can filter from 20Q rows.  The
    file is shared with `game._log_redemption` — both formats are
    tab-delimited so basic grep/awk filtering Just Works.
    """
    tier = g.awarded_tier or LOSE_TIER
    g.reward_code = make_redemption_code(tier.code_prefix)
    try:
        REDEMPTION_LOG.parent.mkdir(parents=True, exist_ok=True)
        iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(g.ended_at or time.time()))
        outcome = "AWARDED" if g.state == PitchState.AWARDED else "CONCEDED"
        # Trim reason to keep the log file scannable.
        reason = (g.verdict_reason or "").replace("\t", " ").replace("\n", " ")[:200]
        line = (
            f"{iso}\t"
            f"{outcome}\t"
            f"game=pitch\t"
            f"turns={g.turn_count}\t"
            f"tier={tier.label}\t"
            f"code={g.reward_code}\t"
            f"reason={reason}\n"
        )
        with REDEMPTION_LOG.open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        # Telemetry hiccup must never kill the game.
        pass
