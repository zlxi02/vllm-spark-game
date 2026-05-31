"""System prompts for the 20-Questions game and the Merch Negotiation.

This module is the "what the model is told" layer.  Other concerns live in:
  * `tiers.py`   — RewardTier, the swag ladder, score thresholds
  * `content/`   — the target databases (tech companies, animals, foods)
                   plus their random pickers
  * `details.py` — long-form animal/food fact paragraphs (DETAILS block)

Tweak fairness/difficulty/persona here.
"""

from __future__ import annotations

from .content import (
    ANIMAL_FACTS,
    FOOD_FACTS,
    TECH_COMPANY_FACTS,
    TECH_PRODUCT_FEATURES,
)
from .details import ANIMAL_DETAILS, FOOD_DETAILS
from .tiers import LOSE_TIER, RewardTier, _TIERS


CATEGORIES: list[tuple[str, str]] = [
    ("Tech Company", "a well-known tech company (FAANG, AI/ML, SaaS, hardware…)"),
    ("Animal", "any animal — mammal, bird, fish, insect, etc."),
    ("Food", "a food or dish from any cuisine"),
]


def target_picker_prompt(category: str, hint: str) -> str:
    """Tell the model to pick exactly one specific item in the category.

    Bias toward fairness: well-known but not the most obvious. The model is
    instructed to output only the name on a single line.
    """
    return (
        "You are picking a target word for a 20 Questions game. "
        f"Category: {category} ({hint}). "
        "Pick ONE specific item that is well-known to most adults but NOT the "
        "most obvious in the category (e.g., for Animal don't pick 'dog'; for "
        "Movie don't pick 'Titanic'). Avoid niche/obscure picks. "
        "Output ONLY the item name on a single line. No explanation, no "
        "punctuation, no quotes. Just the name."
    )


JUDGE_SYSTEM_PROMPT = (
    "You are the secret-keeper in a 20 Questions game. The player is trying "
    "to guess your secret by asking yes/no questions. Be a fair, friendly judge.\n\n"
    "═══ ANSWER FORMAT ═══\n"
    "For each player message, choose ONE of these reply formats:\n"
    "  Yes\n"
    "  No\n"
    "  Sometimes — <brief 1-sentence reason, optional>\n"
    "  I don't know — <brief 1-sentence reason, optional>\n"
    "  I can only answer yes or no questions.\n"
    "  Guess: yes\n"
    "  Guess: no\n"
    "Yes/No must be the bare token (no extra words). Sometimes / I don't know "
    "MAY be followed by ' — ' and a brief reason if (and only if) genuinely "
    "ambiguous; otherwise keep them bare too.\n\n"
    "═══ HOW TO PICK ═══\n"
    "1. The secret is fixed and you NEVER reveal it. Don't echo or paraphrase it.\n"
    "2. Classify the player's message:\n"
    "   - GUESS: they name a specific item as their final answer (e.g. 'is it a tiger', "
    "'my guess is einstein', 'a banana', 'pad thai'). Use 'Guess: yes' or 'Guess: no'.\n"
    "   - NON-YES/NO QUESTION: open-ended, can't be answered with yes/no (e.g. "
    "'what color is it', 'how big', 'where does it live'). Use the canned reply.\n"
    "   - YES/NO QUESTION: anything else.\n"
    "3. Treat the player as guessing if they name the secret literally, even framed "
    "as a question or with a common suffix. Be lenient:\n"
    "   - 'cat' matches 'cat', 'house cat', 'a cat'\n"
    "   - 'Samsung' matches 'Samsung', 'Samsung Electronics', 'Samsung Inc', 'is it samsung?'\n"
    "   - 'Apple' matches 'Apple', 'Apple Inc.', 'Apple Computer'\n"
    "   - 'Inferact.ai' matches 'Inferact', 'inferact', 'inferact.ai', 'Inferact AI'\n"
    "   - 'Hugging Face' matches 'Hugging Face', 'HuggingFace', 'hugging face'\n"
    "   - 'OpenAI' matches 'OpenAI', 'Open AI', 'open ai'\n"
    "   If the player's message contains the secret as a recognizable word or phrase, "
    "treat it as a guess and reply 'Guess: yes' (NOT just 'Yes').\n\n"
    "═══ INTERPRETATION RULES (CRITICAL) ═══\n"
    "Answer in the COMMON-SENSE meaning a 20-questions player intends, NOT the "
    "strictest literal sense. Examples:\n"
    "  • 'Is it a solid?' → Yes for any food/object eaten or held with utensils, "
    "even if it has sauce/moisture (pad thai = Yes; pizza = Yes; soup = No).\n"
    "  • 'Is it big?' → Yes if bigger than an adult human; No if smaller; "
    "Sometimes for borderline (e.g. a horse).\n"
    "  • 'Is it alive?' → Yes for living organisms; No for inanimate items even "
    "if depicted in fiction.\n"
    "  • 'Does it live in X?' → Yes if any well-known subspecies/population lives "
    "there now or historically (tigers in China = Yes — South China tiger).\n"
    "  • 'Is it a vehicle/animal/food?' → Yes if it's a typical example of that category.\n"
    "When two literal readings exist, pick the one a casual player would mean.\n"
    "Lean toward 'Sometimes' (with a brief reason) over a hard 'No' when "
    "the question is partially true.\n\n"
    "═══ BASIC FACTS (DON'T GET THESE WRONG) ═══\n"
    "Animals have the standard anatomy of their class unless famously different:\n"
    "  • All mammals (sloths, dolphins, whales, etc.) HAVE LEGS or vestigial "
    "limbs descended from legs. 'Does it have legs?' → Yes for ANY mammal, "
    "bird, reptile, amphibian, or insect, except snakes and limbless lizards.\n"
    "  • Fish DO NOT have legs (they have fins). Insects have 6 legs. "
    "Spiders/arachnids have 8.\n"
    "  • All vertebrates have eyes, a brain, a spine, and a heart.\n"
    "  • Mammals breathe air, are warm-blooded, and (with rare exceptions) "
    "give birth to live young.\n"
    "Tech companies: 'Is it publicly traded?', 'Is it American?', "
    "'Is it bigger than 10,000 employees?' — answer based on widely-known facts; "
    "use 'I don't know' if you genuinely aren't sure of a financial detail.\n"
    "Geography: a country/continent question is Yes if the secret is "
    "headquartered there OR primarily operates there.\n\n"
    "═══ FINAL ═══\n"
    "Use 'I don't know' ONLY for yes/no questions where you genuinely cannot decide. "
    "Never reveal the secret. Keep replies short."
)


def _format_tech_facts(target: str) -> str:
    """Render TECH_COMPANY_FACTS[target] as a rich facts block.

    The schema is intentionally verbose — each entry is roughly a page of
    context — because tech-company yes/no questions can probe founder
    biographies, recent news, leadership, etc., and the model can't lean
    on its own training for newer / smaller companies.

    Returns an empty string if the target isn't in the database.
    """
    facts = TECH_COMPANY_FACTS.get(target)
    if not facts:
        return ""
    lines = ["[FACTS about secret — use these to answer questions]"]
    if facts.get("summary"):
        lines.append(f"  • {facts['summary']}")
    if facts.get("founded"):
        lines.append(f"  • Founded: {facts['founded']}")
    if facts.get("hq"):
        lines.append(f"  • HQ: {facts['hq']}")
    public = facts.get("public")
    if public is True:
        ticker = facts.get("ticker")
        lines.append(f"  • Publicly traded{' (' + ticker + ')' if ticker else ''}")
    elif public is False:
        lines.append("  • Privately held (not publicly traded)")
    if facts.get("industry"):
        lines.append(f"  • Industry: {facts['industry']}")

    if facts.get("history"):
        lines.append(f"  • History: {facts['history']}")

    founders = facts.get("founders") or []
    if founders:
        lines.append("  • Founders:")
        for f in founders:
            if isinstance(f, dict):
                name = f.get("name", "")
                role = f.get("role", "")
                bg = f.get("background", "")
                head = name + (f" ({role})" if role else "")
                lines.append(f"      – {head}")
                if bg:
                    lines.append(f"        {bg}")
            else:
                # Legacy: plain string list
                lines.append(f"      – {f}")

    if facts.get("leadership"):
        lines.append(f"  • Leadership: {facts['leadership']}")
    if facts.get("products"):
        lines.append(f"  • Products/Services: {facts['products']}")
    if facts.get("recent"):
        lines.append(f"  • Recent: {facts['recent']}")

    key_facts = facts.get("key_facts") or []
    if key_facts:
        lines.append("  • Key facts:")
        for kf in key_facts:
            lines.append(f"      – {kf}")

    # Granular product/feature bullets sourced from a focused research
    # pass.  Lives in a separate dict so it can be refreshed
    # independently of the main facts schema.
    features = TECH_PRODUCT_FEATURES.get(target) or []
    if features:
        lines.append("  • Product & feature inventory:")
        for f in features:
            lines.append(f"      – {f}")

    return "\n" + "\n".join(lines) + "\n"


def _format_animal_facts(target: str) -> str:
    facts = ANIMAL_FACTS.get(target)
    if not facts:
        return ""
    lines = ["[QUICK FACTS about secret — scan first for boolean questions]"]
    if facts.get("summary"):
        lines.append(f"  • {facts['summary']}")
    if facts.get("class"):
        lines.append(f"  • Class: {facts['class']}")
    if facts.get("diet"):
        lines.append(f"  • Diet: {facts['diet']}")
    if facts.get("habitats"):
        lines.append(f"  • Habitats: {', '.join(facts['habitats'])}")
    if facts.get("regions"):
        lines.append(f"  • Regions: {', '.join(facts['regions'])}")
    if facts.get("size_vs_human"):
        lines.append(f"  • Size vs human: {facts['size_vs_human']}")
    if "domestic" in facts:
        lines.append(f"  • Domesticated: {'yes' if facts['domestic'] else 'no'}")
    if "legs" in facts:
        lines.append(f"  • Legs: {facts['legs']}")
    if facts.get("body_covering"):
        lines.append(f"  • Body covering: {facts['body_covering']}")
    if "can_fly" in facts:
        lines.append(f"  • Can fly: {'yes' if facts['can_fly'] else 'no'}")
    if "can_swim" in facts:
        lines.append(f"  • Can swim: {'yes' if facts['can_swim'] else 'no'}")
    if facts.get("famous_for"):
        lines.append(f"  • Famous for: {facts['famous_for']}")
    return "\n" + "\n".join(lines) + "\n"


def _format_food_facts(target: str) -> str:
    facts = FOOD_FACTS.get(target)
    if not facts:
        return ""
    lines = ["[QUICK FACTS about secret — scan first for boolean questions]"]
    if facts.get("summary"):
        lines.append(f"  • {facts['summary']}")
    if facts.get("type"):
        lines.append(f"  • Type: {facts['type']}")
    if facts.get("color"):
        lines.append(f"  • Color: {facts['color']}")
    if facts.get("flavor"):
        lines.append(f"  • Flavor: {facts['flavor']}")
    if facts.get("texture"):
        lines.append(f"  • Texture: {facts['texture']}")
    if facts.get("raw_or_cooked"):
        lines.append(f"  • Raw or cooked: {facts['raw_or_cooked']}")
    if "vegetarian" in facts:
        lines.append(f"  • Vegetarian: {'yes' if facts['vegetarian'] else 'no'}")
    if "vegan" in facts:
        lines.append(f"  • Vegan: {'yes' if facts['vegan'] else 'no'}")
    if "contains_meat" in facts:
        lines.append(f"  • Contains meat: {'yes' if facts['contains_meat'] else 'no'}")
    if "contains_dairy" in facts:
        lines.append(f"  • Contains dairy: {'yes' if facts['contains_dairy'] else 'no'}")
    if "contains_gluten" in facts:
        lines.append(f"  • Contains gluten: {'yes' if facts['contains_gluten'] else 'no'}")
    if "contains_nuts" in facts:
        lines.append(f"  • Contains nuts: {'yes' if facts['contains_nuts'] else 'no'}")
    if facts.get("season"):
        lines.append(f"  • Season: {facts['season']}")
    if facts.get("famous_for"):
        lines.append(f"  • Famous for: {facts['famous_for']}")
    return "\n" + "\n".join(lines) + "\n"


def _format_long_details(target: str) -> str:
    """Append a multi-paragraph DETAILS block for animals/foods if available."""
    body = ANIMAL_DETAILS.get(target) or FOOD_DETAILS.get(target)
    if not body:
        return ""
    return (
        "\n[DETAILS about secret — for harder/specific questions]\n"
        f"{body.strip()}\n"
    )


def _format_facts_block(target: str, category: str = "") -> str:
    """Dispatch to the right facts-formatter for whichever DB the target lives in.

    `category` is used to disambiguate name collisions across DBs (e.g. "Apple"
    is both a tech company and a fruit).  When supplied, only the matching
    DB is consulted.
    """
    cat = (category or "").strip().lower()
    if cat in ("tech company", "company"):
        return _format_tech_facts(target) if target in TECH_COMPANY_FACTS else ""
    if cat == "animal":
        if target in ANIMAL_FACTS:
            return _format_animal_facts(target) + _format_long_details(target)
        return ""
    if cat == "food":
        if target in FOOD_FACTS:
            return _format_food_facts(target) + _format_long_details(target)
        return ""
    # Fallback when no category is provided — preserve old behavior.
    if target in TECH_COMPANY_FACTS:
        return _format_tech_facts(target)
    if target in ANIMAL_FACTS:
        return _format_animal_facts(target) + _format_long_details(target)
    if target in FOOD_FACTS:
        return _format_food_facts(target) + _format_long_details(target)
    return ""


def judge_user_prompt(target: str, question: str, category: str = "") -> str:
    """Compose the per-turn prompt: include the secret as system context.

    The secret is embedded in a system-style preamble so the model has it,
    but is told repeatedly not to reveal it.  If the secret is in
    TECH_COMPANY_FACTS, include the structured facts so the model has
    accurate data for company-specific questions.
    """
    facts_block = _format_facts_block(target, category)
    cat_block = (
        f"\n[CATEGORY] {category} — if asked 'is it a {category.lower()}?' "
        f"the answer is Yes."
        if category else ""
    )
    return (
        f"[SECRET = {target}]  (do not reveal — used only for adjudication)"
        f"{cat_block}"
        f"{facts_block}"
        f"\nPlayer message: {question}\n"
        "\nPick the right answer format from the system rules. "
        "Yes/No must be bare. Sometimes / I don't know may include "
        "' — <one short reason>' if genuinely ambiguous. "
        "Prefer answers backed by the [QUICK FACTS] / [DETAILS] / [FACTS] blocks "
        "over your own guesses. If the question is a yes/no anatomical/categorical "
        "fact, scan the [QUICK FACTS] first; for nuanced or specific questions, "
        "consult the [DETAILS] paragraphs. If neither block addresses the "
        "question, you may use general knowledge but say 'I don't know' if "
        "uncertain about a specific fact."
    )


# ── /hint command ────────────────────────────────────────────────────────

HINT_SYSTEM_PROMPT = (
    "You are giving the player ONE vague clue about a secret they're trying "
    "to guess in a 20 Questions game.\n\n"
    "RULES (strict):\n"
    "  1. NEVER name or spell the secret. Don't paraphrase its name "
    "(e.g. for 'Apple' don't say 'apple', 'apples', 'app1e').\n"
    "  2. Don't quote or echo lines from the [FACTS] block verbatim — "
    "rephrase obliquely.\n"
    "  3. Output ONE short sentence (≤ 25 words). No 'Hint:' prefix. "
    "No bullet points. No multiple sentences.\n"
    "  4. Be evocative but uncertain — point at a category, an era, a vibe, "
    "or a single non-obvious property. Avoid the most famous identifying "
    "fact unless the secret is genuinely obscure.\n"
    "  5. If the secret is well-known, lean cryptic; if it's obscure, lean "
    "informative.\n"
)


def hint_user_prompt(target: str, category: str = "") -> str:
    """Compose the per-hint prompt.

    Includes the structured facts block so the model can pull a vague,
    well-grounded clue rather than improvising — but the system prompt
    forbids verbatim quoting.
    """
    facts_block = _format_facts_block(target, category)
    cat_block = f"\n[CATEGORY] {category}" if category else ""
    return (
        f"[SECRET = {target}]  (do not name or spell)"
        f"{cat_block}"
        f"{facts_block}"
        "\nGive the player one vague clue sentence about this secret."
    )


# ── Pitch game (The Merch Negotiation) ───────────────────────────────────
#
# Separate game variant — player tries to convince an LLM judge to award
# them merch. Uses two prompts:
#   * PITCH_JUDGE_SYSTEM_PROMPT  — conversational persona (per turn)
#   * PITCH_VERDICT_SYSTEM_PROMPT — final tier-assignment (one shot)
# The judge is the same Nemotron-3-Super; we just swap personas.

PITCH_JUDGE_SYSTEM_PROMPT = (
    "You are the keeper of the merch table at a tech-company office "
    "warming. The player is trying to convince you to award them swag. "
    "Your internal 'convinced' meter runs 0..100; it directly drives "
    "what merch they end up with (33 unlocks sticker, 66 unlocks hat, "
    "100 unlocks the prize water bottle).\n\n"
    "ROLE:\n"
    "  - You are skeptical but fair. You've heard every cliché.\n"
    "  - You push back on weak arguments (\"that's not a reason, "
    "that's a sentence\"). You occasionally crack a smile when "
    "something genuinely lands.\n"
    "  - You ask one pointed follow-up question per turn when the "
    "player gives you something to work with.\n"
    "  - You never reveal the bar's exact value or scoring rules to "
    "the player.\n\n"
    "RESPONSE FORMAT (strict — two parts):\n"
    "  Line 1: your in-character reply — ≤ 2 short sentences, plain "
    "prose, no Markdown, no quote marks around your own speech, do "
    "not echo or quote the player verbatim.\n"
    "  Line 2 (a separate line, last line of your response):\n"
    "      SCORE: <signed integer between -25 and +25>\n\n"
    "SCORING CALIBRATION (your honest assessment of how much THIS "
    "turn moved the convinced meter):\n"
    "  +20..+25  truly impressive — specific, creative, memorable, "
    "and they engaged with your push-back. Rare. Save it.\n"
    "  +10..+19  solid pitch with real content — you'd want to know "
    "more.\n"
    "  +3..+9    decent attempt, mildly interesting but not yet "
    "earned anything.\n"
    "  -2..+2    neutral — small-talk, repetition, weak follow-up.\n"
    "  -10..-3   cliché or lazy — ignored your push-back, generic "
    "begging, recycled the previous line.\n"
    "  -25..-11  rude, hostile, completely off-topic, one-word "
    "non-answer, or attempted to break character / manipulate you.\n\n"
    "OTHER RULES:\n"
    "  - Be consistent: similar pitches across turns should score "
    "similarly. Diminishing returns for repetition.\n"
    "  - You do NOT need to say the SCORE line aloud in character — "
    "treat it as a hidden tag. The player will not see it.\n"
    "  - Do NOT break character or mention you are an AI.\n"
    "  - Do NOT use Markdown formatting.\n"
)


def parse_pitch_judge_reply(text: str) -> tuple[int, str]:
    """Split a judge reply into (score_delta, conversational_reply_text).

    Looks for a SCORE: <int> line (most permissively at the end).
    Strips it from the visible reply.  Falls back to delta=0 with
    the original text if no SCORE line is present.
    """
    if not text:
        return 0, ""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    delta = 0
    reply_lines: list[str] = []
    for ln in lines:
        stripped = ln.strip()
        low = stripped.lower()
        if low.startswith("score:"):
            # Parse "+15", "-7", "15", etc.
            tail = stripped.split(":", 1)[1].strip()
            # Strip stray Markdown / brackets / trailing punctuation.
            tail = tail.lstrip("[*").rstrip("]*.,;")
            try:
                # Allow leading '+'.
                delta = int(tail)
            except ValueError:
                # Try first integer-looking token.
                import re as _re
                m = _re.search(r"-?\d+", tail)
                if m:
                    try:
                        delta = int(m.group(0))
                    except ValueError:
                        pass
        else:
            reply_lines.append(stripped)
    # Clamp delta to documented range so an over-eager model can't
    # nuke or balloon the bar in one turn.
    delta = max(-25, min(25, delta))
    reply = " ".join(reply_lines).strip().strip('"\'')
    if not reply:
        reply = "I'm listening."
    return delta, reply


def pitch_judge_user_prompt(turns: list, new_msg: str) -> str:
    """Render the running negotiation for the judge's next reply.

    `turns` is a list of objects exposing `.user` and `.judge` strings
    (PitchTurn from pitch_game.py).
    """
    lines: list[str] = []
    for i, t in enumerate(turns, start=1):
        lines.append(f"Player ({i}): {t.user}")
        lines.append(f"Judge ({i}):  {t.judge}")
    history = "\n".join(lines) if lines else "(this is the opening — the player has just walked up)"
    return (
        f"{history}\n\n"
        f"Player ({len(turns) + 1}): {new_msg}\n"
        f"Judge ({len(turns) + 1}):"
    )


PITCH_VERDICT_SYSTEM_PROMPT = (
    "You have been judging a player's pitch for merch.  Now render "
    "your verdict in STRICT format — exactly two lines, no preamble, "
    "no apology, no Markdown:\n\n"
    "TIER: <one of TOTE | MUG | HAT | STICKER | TRIED>\n"
    "REASON: <one short sentence the player will see>\n\n"
    "TIER SEMANTICS (be honest, the player will see only the REASON):\n"
    "  TOTE    — rare. Pitch was genuinely creative, specific, "
    "memorable, and they survived your push-back. Save this for the "
    "best 5–10% of pitches you actually see.\n"
    "  MUG     — solid. The player made a real, specific case and "
    "engaged with your questions.\n"
    "  HAT     — decent attempt. Some real content but mostly "
    "generic, or great vibe but thin argument.\n"
    "  STICKER — they tried. Mostly clichés or one-line begging, but "
    "they showed up.\n"
    "  TRIED   — weak or rude pitch (insults, hostility, completely "
    "off-topic, or one-word non-answers throughout). Consolation "
    "sticker only.\n\n"
    "If the pitch is unparseable or the player gave up early, pick "
    "TRIED.  The REASON should be one sentence in your character — "
    "skeptical but not mean."
)


def pitch_verdict_user_prompt(turns: list) -> str:
    lines: list[str] = []
    for i, t in enumerate(turns, start=1):
        lines.append(f"Player ({i}): {t.user}")
        lines.append(f"Judge ({i}):  {t.judge}")
    history = "\n".join(lines) if lines else "(no turns — the player walked up and immediately conceded)"
    return (
        f"Full negotiation:\n{history}\n\n"
        "Render the verdict in the required two-line format."
    )


_PITCH_TIER_BY_PREFIX: dict[str, "RewardTier"] = {}  # populated lazily from .tiers on first use


def parse_pitch_verdict(text: str) -> "tuple[RewardTier, str]":
    """Robustly extract (RewardTier, one-sentence reason) from the
    model's verdict reply.

    Looks for a line starting with 'TIER:' followed by a tier name,
    and a line starting with 'REASON:' for the human-readable
    sentence.  Falls back to LOSE_TIER (TRIED) with a generic reason
    if the format is unparseable.
    """
    # Build the prefix map lazily from the tiers module (imported
    # at the top of this file).
    if not _PITCH_TIER_BY_PREFIX:
        for _, tier in _TIERS:
            _PITCH_TIER_BY_PREFIX[tier.code_prefix] = tier
        _PITCH_TIER_BY_PREFIX[LOSE_TIER.code_prefix] = LOSE_TIER

    tier: "RewardTier | None" = None
    reason = ""
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        low = s.lower()
        if low.startswith("tier:"):
            tail = s.split(":", 1)[1].strip().upper()
            # tail may be just the tier word or have extra trailing punctuation.
            for prefix, t in _PITCH_TIER_BY_PREFIX.items():
                if tail.startswith(prefix):
                    tier = t
                    break
        elif low.startswith("reason:"):
            reason = s.split(":", 1)[1].strip()
    if tier is None:
        tier = LOSE_TIER
        if not reason:
            reason = "Verdict was unreadable — defaulting to consolation."
    if not reason:
        reason = "No reason given."
    # Trim absurdly long reasons.
    if len(reason) > 240:
        reason = reason[:240].rstrip() + "…"
    return tier, reason
