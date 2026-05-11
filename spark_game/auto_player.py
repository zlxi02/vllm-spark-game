"""LLM-driven asker agent for auto-run mode.

When auto-run is toggled on (Ctrl-A in the game app), an `AutoPlayer`
instance generates the next yes/no question (or final guess) by feeding
the running conversation history to vLLM.  The agent does NOT know the
secret — it only sees the category and the prior Q/A pairs, same as a
human player.

Streams the question text token-by-token so the chat input can show it
being typed live before being submitted to the existing judge flow.
The judge then answers normally; the loop repeats until the game ends
or auto-run is turned off.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

# Late-imported to avoid a circular dependency: game.py imports prompts,
# llm imports game and auto_player.
from .game import MAX_QUESTIONS, Turn


AUTO_ASKER_SYSTEM_PROMPT = (
    "You are playing 20 Questions as the asker. A secret-keeper has "
    "chosen ONE specific secret from a category — you do NOT know what "
    "it is. Figure it out by asking yes/no questions, then guess.\n\n"
    "Each turn, output EXACTLY ONE short sentence ending in '?'. No "
    "reasoning, no preamble, no quote marks. Either:\n"
    "  1. Ask a strategic yes/no question that narrows the space.\n"
    "  2. Make a guess phrased like 'Is it ___?'\n\n"
    "When to guess vs. ask:\n"
    "  - If you have >80% confidence in a specific answer, guess now.\n"
    "  - If this is your last remaining question, guess — take your "
    "best shot rather than asking another yes/no.\n"
    "  - Otherwise, ask a question that narrows the space.\n\n"
    "Strategy notes:\n"
    "  - Use earlier yes/no answers to eliminate possibilities. Don't "
    "ignore them.\n"
    "  - Branch on broad properties first (size, location, era, "
    "category) before drilling into specifics.\n"
    "  - Don't repeat or paraphrase questions that have already been "
    "answered.\n"
    "  - Fewer questions wins better swag — don't drag it out once "
    "you're confident.\n"
)


def auto_asker_user_prompt(category: str, turns: list[Turn]) -> str:
    """Render the running conversation for the asker LLM.

    Hints (player used /hint) are included because they're public info
    the asker can reason about — even if in auto-mode the agent never
    chooses /hint itself.
    """
    lines: list[str] = []
    q_n = 0
    for t in turns:
        if t.is_hint:
            lines.append(f"  (hint received) {t.judge}")
        else:
            q_n += 1
            lines.append(f"  Q{q_n}: {t.user}  →  {t.judge}")
    history = (
        "\n".join(lines)
        if lines
        else "  (none yet — this is your first question)"
    )
    # Budget: each ordinary turn costs 1, each hint costs 2. The turn
    # being generated *now* is the (used+1)-th. When used+1 == MAX, this
    # is the last shot — the system prompt tells the model to guess.
    used = sum(2 if t.is_hint else 1 for t in turns)
    turn_num = used + 1
    last_marker = " (LAST QUESTION — guess now)" if turn_num >= MAX_QUESTIONS else ""
    return (
        f"Category: {category}\n\n"
        f"History so far:\n{history}\n\n"
        f"This is question {turn_num} of {MAX_QUESTIONS}.{last_marker}\n\n"
        "Your next question or guess (one sentence, ending in '?'):"
    )


class AutoPlayer:
    """Thin wrapper around `LLM.ask_question` for the auto-run loop.

    Kept as a separate class so the agent logic (prompts, history
    serialization) lives apart from the inference plumbing.  The app
    constructs one per session, shares the existing LLM client.
    """

    def __init__(self, llm) -> None:
        # llm is the spark_game.llm.LLM instance; typed loosely to avoid
        # a circular import (LLM imports from this module).
        self._llm = llm

    async def next_question(
        self, category: str, turns: list[Turn]
    ) -> AsyncIterator[str]:
        """Stream the asker's next question token-by-token."""
        async for chunk in self._llm.ask_question(category, turns):
            yield chunk
