"""Async wrapper around vLLM's OpenAI-compatible API.

- Picks the secret target (one-shot, non-streaming, hot temp).
- Judges player questions/guesses (streaming so the chat panel can render
  tokens as they arrive — key for the demo "spectator" effect).
- Produces hints (one-shot, slightly warmer temp) for the /hint command.

We pass `chat_template_kwargs={"enable_thinking": False}` via `extra_body`
so Nemotron skips its CoT scaffolding and replies directly. Judging is
short (one to a few tokens), so thinking adds latency without value.
"""

from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from openai import AsyncOpenAI

from .prompts import (
    HINT_SYSTEM_PROMPT,
    JUDGE_SYSTEM_PROMPT,
    hint_user_prompt,
    judge_user_prompt,
    target_picker_prompt,
)


DEFAULT_BASE_URL = "http://localhost:8000/v1"
DEFAULT_MODEL = "nemotron-3-super"


@dataclass
class StreamStats:
    """Captured for the per-request telemetry log on the stats panel."""
    # First/last-token timings (ms).
    ttft_ms: float | None = None
    total_ms: float | None = None        # alias of ttlt_ms; kept for back-compat
    ttlt_ms: float | None = None
    # Aggregate token throughput numbers.
    tokens: int = 0                      # streamed-token count (chunks)
    tok_per_s: float | None = None       # generation tok/s (decode phase)
    # Token accounting from vLLM's `usage` field (streamed via
    # stream_options={"include_usage": True}).
    prompt_tokens: int = 0
    completion_tokens: int = 0
    # `cached_tokens` is the count of prompt tokens served from the
    # prefix cache (requires `--enable-prefix-caching` on vLLM).  Comes
    # from `usage.prompt_tokens_details.cached_tokens`.  Stays 0 when
    # prefix caching is off.
    cached_tokens: int = 0
    # Derived throughputs.
    input_tps: float | None = None       # prompt_tokens / TTFT
    output_tps: float | None = None      # completion_tokens / decode_secs
    # Per-chunk arrival times (perf_counter seconds since request start)
    # used to compute the inter-token-latency p95.
    chunk_times: list[float] = field(default_factory=list)
    itl_p95_ms: float | None = None


def _p95(values: list[float]) -> float | None:
    """Cheap p95 over a small list (no numpy)."""
    if not values:
        return None
    sorted_vals = sorted(values)
    # rank by ceil(0.95 * n) - 1 with a floor of 0.
    idx = max(0, min(len(sorted_vals) - 1, int(round(0.95 * len(sorted_vals))) - 1))
    return sorted_vals[idx]


def _absorb_usage(stats: StreamStats, usage) -> None:
    """Pull prompt/completion/cached token counts off a usage object.

    Safe to call on any chunk where `usage` is None (no-op) — vLLM
    only emits usage on the final chunk when stream_options.include_usage
    is set.  `prompt_tokens_details.cached_tokens` requires
    --enable-prefix-caching on the server; absent that, it stays 0.
    """
    if usage is None:
        return
    stats.prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    stats.completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    details = getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        stats.cached_tokens = int(getattr(details, "cached_tokens", 0) or 0)


class LLM:
    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str = "unused",
    ) -> None:
        base_url = base_url or os.getenv("VLLM_BASE_URL", DEFAULT_BASE_URL)
        model = model or os.getenv("VLLM_MODEL", DEFAULT_MODEL)
        self._client = AsyncOpenAI(base_url=base_url, api_key=api_key)
        self.model = model
        self.last_stats: StreamStats = StreamStats()

    async def pick_target(self, category: str, hint: str) -> str:
        """Ask the LLM to commit to a single target. Non-streaming."""
        prompt = target_picker_prompt(category, hint)
        resp = await self._client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=20,
            temperature=0.9,
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )
        text = (resp.choices[0].message.content or "").strip()
        # Be defensive: model occasionally adds quotes / trailing punctuation.
        return text.splitlines()[0].strip(' "\'.!?')

    async def judge(self, target: str, question: str, category: str = "") -> AsyncIterator[str]:
        """Stream the judge's reply token-by-token.

        Yields chunks as they arrive. Populates self.last_stats with the
        full per-request metric set (TTFT, TPOT, ITL p95, TTLT, prompt
        / completion tokens, input / output tok/s) once the stream
        completes.
        """
        self.last_stats = StreamStats()
        start = time.perf_counter()
        first_token_at: float | None = None

        stream = await self._client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": judge_user_prompt(target, question, category)},
            ],
            # Long enough for "Sometimes — <one sentence>" but bounded so
            # bare Yes/No replies still come back fast.
            max_tokens=80,
            # Low temperature: we want consistent, factual yes/no judgments.
            # Not too low — at temp=0.05 we sometimes hit oddball first-tokens
            # because the distribution is too peaked. 0.2 is a good middle.
            temperature=0.2,
            stream=True,
            stream_options={"include_usage": True},
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )

        token_count = 0
        async for chunk in stream:
            # When `include_usage=True`, vLLM emits a final chunk that has
            # no choices but does carry `usage`. Pick it up here.
            _absorb_usage(self.last_stats, getattr(chunk, "usage", None))
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta.content
            if delta is None:
                continue
            now = time.perf_counter()
            if first_token_at is None:
                first_token_at = now
                self.last_stats.ttft_ms = (first_token_at - start) * 1000
            self.last_stats.chunk_times.append(now - start)
            token_count += 1
            yield delta

        end = time.perf_counter()
        total_ms = (end - start) * 1000
        self.last_stats.total_ms = total_ms
        self.last_stats.ttlt_ms = total_ms
        self.last_stats.tokens = token_count
        decode_secs = end - (first_token_at or end)
        if decode_secs > 0 and token_count > 0:
            self.last_stats.tok_per_s = token_count / decode_secs

        # Derived throughput numbers. Prefer the API-reported token counts
        # (more accurate than chunk count for output, and the only source
        # we have for prompt). Fall back to streamed count if usage was
        # missing for some reason.
        if self.last_stats.completion_tokens == 0:
            self.last_stats.completion_tokens = token_count
        if self.last_stats.ttft_ms and self.last_stats.ttft_ms > 0 and self.last_stats.prompt_tokens:
            self.last_stats.input_tps = (
                self.last_stats.prompt_tokens / (self.last_stats.ttft_ms / 1000.0)
            )
        if decode_secs > 0 and self.last_stats.completion_tokens:
            self.last_stats.output_tps = self.last_stats.completion_tokens / decode_secs

        # Inter-token gaps (decode-phase only). Skip the first entry which
        # is the prefill-to-first-token interval (already TTFT).
        ct = self.last_stats.chunk_times
        if len(ct) >= 2:
            gaps_ms = [(ct[i] - ct[i - 1]) * 1000 for i in range(1, len(ct))]
            self.last_stats.itl_p95_ms = _p95(gaps_ms)

    async def hint(self, target: str, category: str) -> AsyncIterator[str]:
        """Stream a vague clue about the secret, token-by-token.

        Costs the player 2 questions in the game-state accounting (see
        `game.record_hint`).  Streamed so the per-request log captures
        the same TTFT / TPOT / ITL p95 metrics it captures for the
        judge — and so spectators see the clue type out the same way
        the judge replies do.

        Yields chunks; populates self.last_stats once the stream ends.
        """
        self.last_stats = StreamStats()
        start = time.perf_counter()
        first_token_at: float | None = None

        stream = await self._client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": HINT_SYSTEM_PROMPT},
                {"role": "user", "content": hint_user_prompt(target, category)},
            ],
            # Single short sentence — keep it tight.
            max_tokens=80,
            # Warmer than judging so multiple hints in one game don't
            # repeat themselves verbatim.
            temperature=0.7,
            stream=True,
            stream_options={"include_usage": True},
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )

        # Strip stray "Hint:" / quote prefixes the model sometimes adds,
        # but only on the very first chunk so we don't keep scanning.
        leading_buf = ""
        prefix_stripped = False

        token_count = 0
        async for chunk in stream:
            _absorb_usage(self.last_stats, getattr(chunk, "usage", None))
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta.content
            if delta is None:
                continue
            now = time.perf_counter()
            if first_token_at is None:
                first_token_at = now
                self.last_stats.ttft_ms = (first_token_at - start) * 1000
            self.last_stats.chunk_times.append(now - start)
            token_count += 1

            if not prefix_stripped:
                leading_buf += delta
                # Wait until we have enough text to safely scan/strip,
                # or until we've collected more than the longest prefix
                # we care about.
                if len(leading_buf) < 8 and "\n" not in leading_buf:
                    continue
                cleaned = leading_buf
                for prefix in ("Hint:", "hint:", "HINT:", "Clue:", "clue:"):
                    if cleaned.startswith(prefix):
                        cleaned = cleaned[len(prefix):].lstrip()
                        break
                cleaned = cleaned.lstrip(' "\'“')
                prefix_stripped = True
                if cleaned:
                    yield cleaned
                continue

            yield delta

        # Flush any tail still in leading_buf (very short hint).
        if not prefix_stripped and leading_buf:
            cleaned = leading_buf
            for prefix in ("Hint:", "hint:", "HINT:", "Clue:", "clue:"):
                if cleaned.startswith(prefix):
                    cleaned = cleaned[len(prefix):].lstrip()
                    break
            cleaned = cleaned.lstrip(' "\'“')
            if cleaned:
                yield cleaned

        end = time.perf_counter()
        total_ms = (end - start) * 1000
        self.last_stats.total_ms = total_ms
        self.last_stats.ttlt_ms = total_ms
        self.last_stats.tokens = token_count
        decode_secs = end - (first_token_at or end)
        if decode_secs > 0 and token_count > 0:
            self.last_stats.tok_per_s = token_count / decode_secs

        if self.last_stats.completion_tokens == 0:
            self.last_stats.completion_tokens = token_count
        if self.last_stats.ttft_ms and self.last_stats.ttft_ms > 0 and self.last_stats.prompt_tokens:
            self.last_stats.input_tps = (
                self.last_stats.prompt_tokens / (self.last_stats.ttft_ms / 1000.0)
            )
        if decode_secs > 0 and self.last_stats.completion_tokens:
            self.last_stats.output_tps = self.last_stats.completion_tokens / decode_secs

        ct = self.last_stats.chunk_times
        if len(ct) >= 2:
            gaps_ms = [(ct[i] - ct[i - 1]) * 1000 for i in range(1, len(ct))]
            self.last_stats.itl_p95_ms = _p95(gaps_ms)

    async def ask_question(
        self, category: str, turns: list
    ) -> AsyncIterator[str]:
        """Stream the auto-asker agent's next question.

        Used by auto-run mode (Ctrl-A in the game app).  The agent does
        NOT see the secret — only the category and prior Q/A turns.
        Populates self.last_stats with the same per-request metrics as
        judge() / hint().
        """
        # Local import avoids a circular dependency: game → prompts and
        # auto_player → game, while llm is imported by both.
        from .auto_player import AUTO_ASKER_SYSTEM_PROMPT, auto_asker_user_prompt

        self.last_stats = StreamStats()
        start = time.perf_counter()
        first_token_at: float | None = None

        stream = await self._client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": AUTO_ASKER_SYSTEM_PROMPT},
                {"role": "user", "content": auto_asker_user_prompt(category, turns)},
            ],
            # One short sentence — keep it tight.
            max_tokens=60,
            # Warmer so questions vary across runs/turns and the agent
            # explores instead of always asking the same opener.
            temperature=0.7,
            stream=True,
            stream_options={"include_usage": True},
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )

        token_count = 0
        async for chunk in stream:
            _absorb_usage(self.last_stats, getattr(chunk, "usage", None))
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta.content
            if delta is None:
                continue
            now = time.perf_counter()
            if first_token_at is None:
                first_token_at = now
                self.last_stats.ttft_ms = (first_token_at - start) * 1000
            self.last_stats.chunk_times.append(now - start)
            token_count += 1
            yield delta

        end = time.perf_counter()
        total_ms = (end - start) * 1000
        self.last_stats.total_ms = total_ms
        self.last_stats.ttlt_ms = total_ms
        self.last_stats.tokens = token_count
        decode_secs = end - (first_token_at or end)
        if decode_secs > 0 and token_count > 0:
            self.last_stats.tok_per_s = token_count / decode_secs

        if self.last_stats.completion_tokens == 0:
            self.last_stats.completion_tokens = token_count
        if self.last_stats.ttft_ms and self.last_stats.ttft_ms > 0 and self.last_stats.prompt_tokens:
            self.last_stats.input_tps = (
                self.last_stats.prompt_tokens / (self.last_stats.ttft_ms / 1000.0)
            )
        if decode_secs > 0 and self.last_stats.completion_tokens:
            self.last_stats.output_tps = self.last_stats.completion_tokens / decode_secs

        ct = self.last_stats.chunk_times
        if len(ct) >= 2:
            gaps_ms = [(ct[i] - ct[i - 1]) * 1000 for i in range(1, len(ct))]
            self.last_stats.itl_p95_ms = _p95(gaps_ms)

    # ── Pitch game (The Merch Negotiation) ─────────────────────────────

    async def _stream(
        self,
        messages: list[dict],
        *,
        max_tokens: int,
        temperature: float,
    ) -> AsyncIterator[str]:
        """Shared streaming-completion loop.

        Populates self.last_stats with the same per-request metric set
        the other streaming methods produce (TTFT, TPOT, ITL p95,
        cached_tokens, input/output tps).  Used by the pitch-game
        methods below; the older judge/hint/ask_question methods
        predate this helper and stayed inline for now.
        """
        self.last_stats = StreamStats()
        start = time.perf_counter()
        first_token_at: float | None = None

        stream = await self._client.chat.completions.create(
            model=self.model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            stream=True,
            stream_options={"include_usage": True},
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )

        token_count = 0
        async for chunk in stream:
            _absorb_usage(self.last_stats, getattr(chunk, "usage", None))
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta.content
            if delta is None:
                continue
            now = time.perf_counter()
            if first_token_at is None:
                first_token_at = now
                self.last_stats.ttft_ms = (first_token_at - start) * 1000
            self.last_stats.chunk_times.append(now - start)
            token_count += 1
            yield delta

        end = time.perf_counter()
        total_ms = (end - start) * 1000
        self.last_stats.total_ms = total_ms
        self.last_stats.ttlt_ms = total_ms
        self.last_stats.tokens = token_count
        decode_secs = end - (first_token_at or end)
        if decode_secs > 0 and token_count > 0:
            self.last_stats.tok_per_s = token_count / decode_secs

        if self.last_stats.completion_tokens == 0:
            self.last_stats.completion_tokens = token_count
        if self.last_stats.ttft_ms and self.last_stats.ttft_ms > 0 and self.last_stats.prompt_tokens:
            self.last_stats.input_tps = (
                self.last_stats.prompt_tokens / (self.last_stats.ttft_ms / 1000.0)
            )
        if decode_secs > 0 and self.last_stats.completion_tokens:
            self.last_stats.output_tps = self.last_stats.completion_tokens / decode_secs

        ct = self.last_stats.chunk_times
        if len(ct) >= 2:
            gaps_ms = [(ct[i] - ct[i - 1]) * 1000 for i in range(1, len(ct))]
            self.last_stats.itl_p95_ms = _p95(gaps_ms)

    async def pitch_judge_stream(
        self, turns: list, new_msg: str
    ) -> AsyncIterator[str]:
        """Stream the merch-keeper judge's in-character reply to the
        latest player message in a pitch negotiation."""
        from .prompts import PITCH_JUDGE_SYSTEM_PROMPT, pitch_judge_user_prompt
        async for chunk in self._stream(
            messages=[
                {"role": "system", "content": PITCH_JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": pitch_judge_user_prompt(turns, new_msg)},
            ],
            max_tokens=140,
            temperature=0.7,
        ):
            yield chunk

    async def pitch_verdict(self, turns: list) -> AsyncIterator[str]:
        """Stream the final two-line verdict (TIER + REASON).

        Lower temperature than the conversational judge so tier picks
        stay consistent across runs.
        """
        from .prompts import PITCH_VERDICT_SYSTEM_PROMPT, pitch_verdict_user_prompt
        async for chunk in self._stream(
            messages=[
                {"role": "system", "content": PITCH_VERDICT_SYSTEM_PROMPT},
                {"role": "user", "content": pitch_verdict_user_prompt(turns)},
            ],
            max_tokens=80,
            temperature=0.2,
        ):
            yield chunk

    async def pitch_player(self, turns: list) -> AsyncIterator[str]:
        """Stream the auto-mode pitcher's next pitch line.

        Symmetric with `ask_question` for the 20Q auto-asker.
        """
        from .pitch_player import PITCH_PITCHER_SYSTEM_PROMPT, pitch_pitcher_user_prompt
        async for chunk in self._stream(
            messages=[
                {"role": "system", "content": PITCH_PITCHER_SYSTEM_PROMPT},
                {"role": "user", "content": pitch_pitcher_user_prompt(turns)},
            ],
            max_tokens=120,
            temperature=0.85,
        ):
            yield chunk

    async def warmup(self) -> None:
        """Fire a tiny request to trigger Inductor JIT compile + warm cache."""
        try:
            await self._client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": "ping"}],
                max_tokens=3,
                temperature=0.0,
                extra_body={"chat_template_kwargs": {"enable_thinking": False}},
            )
        except Exception:
            # Non-fatal: vLLM may not be ready yet at app launch.
            pass
