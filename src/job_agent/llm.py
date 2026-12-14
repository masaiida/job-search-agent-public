"""Thin wrapper around the Anthropic SDK.

Centralizes the client, the cached profile system prompt, the web-search
agentic loop, and JSON extraction so the feature modules (discovery,
matching, linkedin) stay focused on their prompts.
"""

from __future__ import annotations

import json
import re
import threading
from typing import Any

import anthropic

from .config import Settings

# Per-call web budget. Each angle search is ONE HTTP call bounded by the
# client's 1200s timeout (below); every web_search use inside that call adds
# real network latency (search + result fetch) before the server can respond,
# so max_uses is the most direct lever on whether a single call finishes
# inside that ceiling — not response size, not how many roles are requested.
# REDUCED 3->2 after production runs kept hitting APITimeoutError on 4-7 of 9
# angles even at a conservative per_angle. discovery.py's max_iterations=3
# still allows the model to resume (a fresh call, fresh 20-min budget) if 2
# searches aren't enough — this only shrinks the unit of work in any ONE call.
WEB_SEARCH_TOOL = {"type": "web_search_20260209", "name": "web_search", "max_uses": 2}
WEB_FETCH_TOOL = {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 3}

# Approx USD per 1M tokens (input, output) for the cost estimate in the log.
_PRICES = {"opus": (5.0, 25.0), "sonnet": (3.0, 15.0), "haiku": (1.0, 5.0)}

_BASE_SYSTEM = (
    "You are a meticulous job-search assistant working on behalf of one person. "
    "You only surface roles that are a genuine fit for their background and "
    "aspirations, and you are honest about weak matches. You never fabricate "
    "roles, companies, URLs, or people — if you are unsure a detail is real, "
    "you omit it. You search broadly using job boards to find leads, then track "
    "down each role's direct application page on the company's own site."
)


class LLM:
    def __init__(self, settings: Settings):
        self.settings = settings
        # A wide web-search + fetch turn can legitimately run for many minutes,
        # so allow up to 20 minutes per request. The workflow job timeout is the
        # real backstop, and discovery degrades gracefully on any failure.
        self.client = anthropic.Anthropic(
            api_key=settings.anthropic_api_key,
            timeout=1200.0,
            # 0 SDK retries — the SDK's internal retry multiplies the per-call timeout
            # by (1 + max_retries), turning a 20-min timeout into 60 min per call.
            # _search_angle() handles application-level retries explicitly instead.
            max_retries=0,
        )
        self.model = settings.model
        # Token accounting for the per-run cost estimate (thread-safe: angle
        # searches run concurrently).
        self._usage_lock = threading.Lock()
        self._tok = {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0}

    def _add_usage(self, usage: Any) -> None:
        if usage is None:
            return
        with self._usage_lock:
            self._tok["in"] += getattr(usage, "input_tokens", 0) or 0
            self._tok["out"] += getattr(usage, "output_tokens", 0) or 0
            self._tok["cache_read"] += getattr(usage, "cache_read_input_tokens", 0) or 0
            self._tok["cache_write"] += getattr(usage, "cache_creation_input_tokens", 0) or 0

    def usage_summary(self) -> str:
        pin, pout = next(
            (p for k, p in _PRICES.items() if k in self.model), _PRICES["sonnet"]
        )
        t = self._tok
        cost = (
            t["in"] * pin
            + t["out"] * pout
            + t["cache_read"] * pin * 0.1
            + t["cache_write"] * pin * 1.25
        ) / 1_000_000
        total_in = t["in"] + t["cache_read"] + t["cache_write"]
        return (
            f"~${cost:.2f} in model tokens this run "
            f"({total_in:,} in / {t['out']:,} out; model={self.model}). "
            f"Web search/fetch fees are billed separately (~$0.01/search)."
        )

    def system_blocks(self) -> list[dict[str, Any]]:
        """System prompt with the (large, stable) profile cached as a prefix."""
        return [
            {"type": "text", "text": _BASE_SYSTEM},
            {
                "type": "text",
                "text": "The person's career profile:\n\n" + self.settings.profile_brief(),
                # Stable across the whole run -> cache it once, reuse everywhere.
                "cache_control": {"type": "ephemeral"},
            },
        ]

    def complete(
        self,
        user_prompt: str,
        *,
        use_web: bool = False,
        use_fetch: bool = False,
        max_tokens: int = 8000,
        max_iterations: int = 5,
        effort: str = "medium",
    ) -> str:
        """Run a single user turn, optionally with web search (+ fetch).

        `use_web` enables web_search; `use_fetch` additionally enables web_fetch
        (reading full pages — expensive, so off by default). Returns the
        concatenated final text. Handles the server-tool agentic loop
        (pause_turn) transparently, bounded by `max_iterations`, the tools'
        `max_uses`, and the client timeout so it always terminates.
        """
        tools: list[dict[str, Any]] = []
        if use_web:
            tools.append(WEB_SEARCH_TOOL)
            if use_fetch:
                tools.append(WEB_FETCH_TOOL)
        messages: list[dict[str, Any]] = [{"role": "user", "content": user_prompt}]

        last_text = ""
        container_id: str | None = None
        for _ in range(max_iterations):
            create_kwargs: dict[str, Any] = dict(
                model=self.model,
                max_tokens=max_tokens,
                thinking={"type": "adaptive"},
                output_config={"effort": effort},
                system=self.system_blocks(),
                tools=tools,
                messages=messages,
            )
            # On resume, hand back the server-tool container — without it the API
            # rejects the turn with "container_id is required when there are
            # pending tool uses" (the recurring BadRequestError that killed angles).
            if container_id:
                create_kwargs["container"] = container_id
            resp = self.client.messages.create(**create_kwargs)
            self._add_usage(getattr(resp, "usage", None))
            cont = getattr(resp, "container", None)
            if cont is not None:
                container_id = getattr(cont, "id", None) or container_id
            last_text = "".join(b.text for b in resp.content if b.type == "text")
            if resp.stop_reason == "pause_turn":
                # Server tool loop hit its cap; resume by echoing content back.
                messages.append({"role": "assistant", "content": resp.content})
                continue
            return last_text

        # Ran out of iterations — return whatever text we have rather than
        # crashing the whole run. Callers tolerate empty/partial output.
        return last_text

    @staticmethod
    def extract_json(text: str) -> Any:
        """Pull the first JSON value out of a model response.

        Tolerates ```json fences and leading/trailing prose.
        """
        fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
        candidate = fenced.group(1) if fenced else text
        # Find the outermost array or object.
        start = min(
            (i for i in (candidate.find("["), candidate.find("{")) if i != -1),
            default=-1,
        )
        if start == -1:
            raise ValueError(f"No JSON found in model output:\n{text[:500]}")
        decoder = json.JSONDecoder()
        obj, _ = decoder.raw_decode(candidate[start:].strip())
        return obj
