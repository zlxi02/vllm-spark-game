"""Async wrapper around vLLM's OpenAI-compatible API.

- Picks the secret target (one-shot, non-streaming, hot temp).
- Judges player questions/guesses (streaming so the chat panel can render
  tokens as they arrive — key for the demo "spectator" effect).

We pass `chat_template_kwargs={"enable_thinking": False}` via `extra_body`
so Nemotron skips its CoT scaffolding and replies directly. Judging is
short (one to a few tokens), so thinking adds latency without value.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from openai import AsyncOpenAI

from .prompts import JUDGE_SYSTEM_PROMPT, judge_user_prompt, target_picker_prompt


DEFAULT_BASE_URL = "http://localhost:8000/v1"
DEFAULT_MODEL = "nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-NVFP4"


@dataclass
class StreamStats:
    """Captured for the stats panel."""
    ttft_ms: float | None = None       # time to first token
    total_ms: float | None = None      # full response time
    tokens: int = 0
    tok_per_s: float | None = None


class LLM:
    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        model: str = DEFAULT_MODEL,
        api_key: str = "unused",
    ) -> None:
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

        Yields chunks as they arrive. Updates self.last_stats with TTFT and
        token count for the stats panel.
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
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )

        token_count = 0
        async for chunk in stream:
            delta = chunk.choices[0].delta.content if chunk.choices else None
            if delta is None:
                continue
            if first_token_at is None:
                first_token_at = time.perf_counter()
                self.last_stats.ttft_ms = (first_token_at - start) * 1000
            token_count += 1
            yield delta

        end = time.perf_counter()
        self.last_stats.total_ms = (end - start) * 1000
        self.last_stats.tokens = token_count
        gen_secs = (end - (first_token_at or end))
        if gen_secs > 0 and token_count > 0:
            self.last_stats.tok_per_s = token_count / gen_secs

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
