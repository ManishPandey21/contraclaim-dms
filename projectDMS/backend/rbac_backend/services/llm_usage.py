"""Per-call model usage: tokens, cached tokens, latency, outcome and estimated cost.

The provider reports token usage on each completion, but ``LLMGenerator.generate``
returns only text, and changing that return type would touch every caller. A
caller that wants the usage of the calls it makes opens ``capture()``; the
generator ``record``s into it when one is open and does nothing otherwise.

Only counts, model names, timings and error *types* are kept: never prompt or
completion text, document content, error messages or credentials. Cost is an
estimate from a published price table, labelled as such, not a billed amount.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterator, Optional, Tuple

#: USD per million tokens: (input, cached input, output). Estimates only; update
#: with the provider's published prices. A model not listed gets no estimate.
PRICE_PER_MILLION: Dict[str, Tuple[float, float, float]] = {
    "gpt-4o": (2.50, 1.25, 10.00),
    "gpt-4o-mini": (0.15, 0.075, 0.60),
}

_current: ContextVar[Optional[Dict[str, Any]]] = ContextVar("llm_usage", default=None)


@contextmanager
def capture() -> Iterator[Dict[str, Any]]:
    """Collect usage of the model calls made inside the block."""
    box: Dict[str, Any] = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "models": []}
    token = _current.set(box)
    try:
        yield box
    finally:
        _current.reset(token)


def record(provider: str, model: Optional[str], usage: Any) -> None:
    """Add one completion's usage to the open capture, if any."""
    box = _current.get()
    if box is None:
        return
    box["calls"] += 1
    if model and model not in box["models"]:
        box["models"].append(model)
    box["provider"] = provider
    if usage is None:
        return
    box["prompt_tokens"] += int(getattr(usage, "prompt_tokens", 0) or 0)
    box["completion_tokens"] += int(getattr(usage, "completion_tokens", 0) or 0)
    details = getattr(usage, "prompt_tokens_details", None)
    box["cached_tokens"] += int(getattr(details, "cached_tokens", 0) or 0)


def estimate_cost_usd(model: Optional[str], prompt_tokens: int, cached_tokens: int, completion_tokens: int) -> Optional[float]:
    prices = PRICE_PER_MILLION.get(str(model or ""))
    if prices is None:
        return None
    full_input = max(0, prompt_tokens - cached_tokens)
    cost = (full_input * prices[0] + cached_tokens * prices[1] + completion_tokens * prices[2]) / 1_000_000
    return round(cost, 6)


def summarise(box: Dict[str, Any], *, latency_ms: int, outcome: str, error_type: Optional[str],
              fallback_model: Optional[str]) -> Dict[str, Any]:
    """The usage record stored on a step: counts and timings only."""
    model = (box.get("models") or [fallback_model])[0] if (box.get("models") or fallback_model) else None
    return {
        "provider": box.get("provider"),
        "model": model,
        "calls": box["calls"],
        "prompt_tokens": box["prompt_tokens"],
        "cached_tokens": box["cached_tokens"],
        "completion_tokens": box["completion_tokens"],
        "latency_ms": latency_ms,
        "outcome": outcome,
        "error_type": error_type,
        "estimated_cost_usd": estimate_cost_usd(model, box["prompt_tokens"], box["cached_tokens"], box["completion_tokens"])
        if box["calls"]
        else 0.0,
    }
