"""Auto-mode pitcher for "The Merch Negotiation".

When the player toggles auto-run (Ctrl-A) in the pitch app, a
`PitchAutoPitcher` reads the running negotiation history and produces
the next pitch line.  The judge then replies normally; the loop
continues until the verdict.

Mirrors `auto_player.py` for the 20-Questions game.  The pitcher does
not know what tier it's going to get — it only sees the conversation
so far and is asked to be persuasive.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from .pitch_game import PitchTurn


PITCH_PITCHER_SYSTEM_PROMPT = (
    "You are pitching a skeptical merch keeper to award you swag at a "
    "tech-company office warming.  Available tiers, best to worst: "
    "TOTE, MUG, HAT, STICKER.  The keeper is curmudgeonly and pushes "
    "back on clichés.\n\n"
    "Each turn, output exactly ONE short message — 1–2 sentences, "
    "plain prose, no Markdown, no quote marks around your own speech. "
    "Either:\n"
    "  1. Open with a creative, specific pitch that gives them "
    "something to chew on.\n"
    "  2. Adapt to their push-back — answer their question, raise the "
    "stakes, or change tack.\n\n"
    "STRATEGY:\n"
    "  - Be specific and weird.  Generic begging gets you a sticker.\n"
    "  - Engage with their challenges — don't ignore the keeper's "
    "previous question.\n"
    "  - Humour is welcome but earn it; corny one-liners land flat.\n"
    "  - If you can name the tier you want (e.g. \"the tote\") with a "
    "reason that fits the item, that helps.\n"
    "  - You may invent personal facts/anecdotes — this is a roleplay.\n"
    "  - Never insult the keeper or break character.\n"
)


def pitch_pitcher_user_prompt(turns: list[PitchTurn]) -> str:
    """Render the running negotiation for the pitcher's next line."""
    if not turns:
        return (
            "You have just walked up to the merch table.  The keeper is "
            "waiting.  Open with your best line."
        )
    lines: list[str] = []
    for i, t in enumerate(turns, start=1):
        lines.append(f"You said ({i}): {t.user}")
        lines.append(f"Keeper ({i}):  {t.judge}")
    history = "\n".join(lines)
    return (
        f"Negotiation so far:\n{history}\n\n"
        "Your next line (one short message, ends a thought; no preamble):"
    )


class PitchAutoPitcher:
    """Thin wrapper around `LLM.pitch_player` for the auto-run loop.

    Kept as its own class so the agent logic (prompts, history
    serialization) lives apart from the inference plumbing — same
    pattern as `auto_player.AutoPlayer`.
    """

    def __init__(self, llm) -> None:
        self._llm = llm

    async def next_pitch(self, turns: list[PitchTurn]) -> AsyncIterator[str]:
        async for chunk in self._llm.pitch_player(turns):
            yield chunk
