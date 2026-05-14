"""Reward tiers + scoring helpers shared by both games.

The same physical swag pool (tote, hat, sticker, water bottle) is awarded
by both the 20-Questions game (by attempt count) and the Merch-Negotiation
game (by final keeper-mood score).  This module is the single source of
truth for the mapping; tweak ladder difficulty here, not in `game.py` or
`pitch_game.py`.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RewardTier:
    code_prefix: str
    label: str
    swag: str
    color: str   # Textual / Rich color name


# ── 20-Questions ladder (by attempt count) ────────────────────────────────
#
# Mapping is by attempt count when WIN.  Catch-all LOSE handled separately.
# Top tier (1–7) awards a choice between the tote and the water bottle —
# the MUG tier was collapsed into TOTE so the top of the ladder is wider
# and matches the pitch-game prize.
_TIERS: list[tuple[range, RewardTier]] = [
    (range(1, 8),   RewardTier("TOTE",    "Top tier", "tote or water bottle (your pick)", "yellow")),
    (range(8, 16),  RewardTier("HAT",     "Solid",    "hat",                              "cyan")),
    (range(16, 21), RewardTier("STICKER", "Sticker",  "sticker",                          "blue")),
]
LOSE_TIER = RewardTier("TRIED", "Nice try", "sticker (consolation)", "white")


# ── Pitch-game prize (top of mood bar) ────────────────────────────────────
#
# Earned by maxing out the keeper-mood bar (score == PITCH_MAX_SCORE).
# Player picks between the tote and the water bottle — same as 20Q top tier.
WATER_BOTTLE_TIER = RewardTier(
    code_prefix="WATER",
    label="Hydration hero",
    swag="tote or water bottle (your pick)",
    color="bright_cyan",
)

# Pitch-game thresholds (score lives in [0, 100]).
PITCH_MAX_SCORE: int = 100
PITCH_HAT_THRESHOLD: int = 66
PITCH_STICKER_THRESHOLD: int = 33


def reward_for_attempts(attempts: int, won: bool) -> RewardTier:
    """Return the reward tier for a 20Q game outcome.

    Args:
        attempts: total questions/guesses the player used.
        won: True if the player guessed the secret.
    """
    if not won:
        return LOSE_TIER
    for rng, tier in _TIERS:
        if attempts in rng:
            return tier
    # > 20 questions while WON shouldn't happen, but degrade gracefully
    return LOSE_TIER


def pitch_tier_for_score(score: int) -> RewardTier:
    """Map a final keeper-mood score (0..100) to a pitch-game reward tier.

    - 100      : WATER BOTTLE (auto-awarded the moment the bar maxes)
    - 66..99   : HAT
    - 33..65   : STICKER
    - 0..32    : TRIED (consolation)
    """
    if score >= PITCH_MAX_SCORE:
        return WATER_BOTTLE_TIER
    if score >= PITCH_HAT_THRESHOLD:
        # Reuse the 20Q HAT tier — same swag.
        for _, tier in _TIERS:
            if tier.code_prefix == "HAT":
                return tier
    if score >= PITCH_STICKER_THRESHOLD:
        for _, tier in _TIERS:
            if tier.code_prefix == "STICKER":
                return tier
    return LOSE_TIER


def pitch_tier_next_threshold(score: int) -> tuple[int, RewardTier] | None:
    """How many points until the *next* tier opens up, and what it is.

    Returns (points_remaining, target_tier) or None if at max.
    """
    if score >= PITCH_MAX_SCORE:
        return None
    if score < PITCH_STICKER_THRESHOLD:
        return (PITCH_STICKER_THRESHOLD - score, pitch_tier_for_score(PITCH_STICKER_THRESHOLD))
    if score < PITCH_HAT_THRESHOLD:
        return (PITCH_HAT_THRESHOLD - score, pitch_tier_for_score(PITCH_HAT_THRESHOLD))
    return (PITCH_MAX_SCORE - score, WATER_BOTTLE_TIER)
