"""Per-call model usage: tokens, cached tokens, latency, retries, outcome and estimated cost.

The provider reports token usage on each completion, but ``LLMGenerator.generate``
returns only text, and changing that return type would touch every caller. A
caller that wants the usage of the calls it makes opens ``capture()``; the
generator and the embedding client ``record`` into every capture open in the
current task, and do nothing when none is open.

Captures nest. A Bench skill step opens one inside the run pipeline's, and a
pipeline stage (``stage("planning")``) opens one inside the run's; a call is
counted in each open capture, so a run total includes its stages and a step
total stays the step's own. Failed calls are recorded too (``record_failure``),
with the exception *type* only.

Only counts, model names, timings and error *types* are kept: never prompt or
completion text, document content, error messages or credentials. Cost is an
estimate from a published price table, labelled as such, not a billed amount.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Awaitable, Dict, Iterator, List, Optional, Tuple, TypeVar

#: USD per million tokens: (input, cached input, output). Estimates only; update
#: with the provider's published prices. A model not listed gets no estimate.
PRICE_PER_MILLION: Dict[str, Tuple[float, float, float]] = {
    "gpt-4o": (2.50, 1.25, 10.00),
    "gpt-4o-mini": (0.15, 0.075, 0.60),
    "text-embedding-3-small": (0.02, 0.02, 0.0),
    "text-embedding-3-large": (0.13, 0.13, 0.0),
}

T = TypeVar("T")

#: Every capture open in the current task, outermost first.
_open: ContextVar[Tuple[Dict[str, Any], ...]] = ContextVar("llm_usage", default=())


def _new_box() -> Dict[str, Any]:
    return {
        "calls": 0,
        "failed_calls": 0,
        "retries": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cached_tokens": 0,
        "embedding_calls": 0,
        "embedding_tokens": 0,
        "call_latency_ms": 0,
        "models": [],
        "error_types": [],
        "by_model": {},
        "stages": {},
    }


@contextmanager
def capture() -> Iterator[Dict[str, Any]]:
    """Collect usage of the model calls made inside the block (and any nested block)."""
    box = _new_box()
    token = _open.set((*_open.get(), box))
    try:
        yield box
    finally:
        _open.reset(token)


@contextmanager
def stage(name: str) -> Iterator[Dict[str, Any]]:
    """A named capture whose summary is filed under the enclosing capture's ``stages``.

    Outside any capture it still collects, and files nowhere.
    """
    enclosing = _open.get()
    parent = enclosing[-1] if enclosing else None
    started = time.perf_counter()
    with capture() as box:
        try:
            yield box
        finally:
            if parent is not None:
                summary = summarise(
                    box,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    outcome="error" if box["failed_calls"] and not box["calls"] else "ok",
                    error_type=box["error_types"][0] if box["error_types"] else None,
                    fallback_model=None,
                )
                summary.pop("stages", None)
                parent["stages"][name] = summary


def _model_entry(box: Dict[str, Any], model: Optional[str]) -> Dict[str, Any]:
    key = str(model or "unknown")
    if model and model not in box["models"]:
        box["models"].append(model)
    return box["by_model"].setdefault(
        key, {"calls": 0, "failed_calls": 0, "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0}
    )


def record(
    provider: str,
    model: Optional[str],
    usage: Any,
    *,
    kind: str = "chat",
    latency_ms: Optional[int] = None,
    retries: int = 0,
) -> None:
    """Add one successful call's usage to every open capture."""
    for box in _open.get():
        entry = _model_entry(box, model)
        box["provider"] = provider
        box["retries"] += max(0, int(retries or 0))
        box["call_latency_ms"] += max(0, int(latency_ms or 0))
        prompt = int(getattr(usage, "prompt_tokens", 0) or 0) if usage is not None else 0
        if kind == "embedding":
            box["embedding_calls"] += 1
            box["embedding_tokens"] += prompt
            entry["calls"] += 1
            entry["prompt_tokens"] += prompt
            continue
        box["calls"] += 1
        entry["calls"] += 1
        if usage is None:
            continue
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
        details = getattr(usage, "prompt_tokens_details", None)
        cached = int(getattr(details, "cached_tokens", 0) or 0)
        box["prompt_tokens"] += prompt
        box["completion_tokens"] += completion
        box["cached_tokens"] += cached
        entry["prompt_tokens"] += prompt
        entry["completion_tokens"] += completion
        entry["cached_tokens"] += cached


def record_failure(
    provider: str,
    model: Optional[str],
    error_type: str,
    *,
    kind: str = "chat",
    latency_ms: Optional[int] = None,
    retries: int = 0,
) -> None:
    """Count one call that failed after the client's own retries. Type only, never the message."""
    for box in _open.get():
        entry = _model_entry(box, model)
        box["provider"] = provider
        box["failed_calls"] += 1
        entry["failed_calls"] += 1
        box["retries"] += max(0, int(retries or 0))
        box["call_latency_ms"] += max(0, int(latency_ms or 0))
        label = f"{kind}:{error_type}" if kind != "chat" else str(error_type)
        if label not in box["error_types"]:
            box["error_types"].append(label)


def estimate_cost_usd(model: Optional[str], prompt_tokens: int, cached_tokens: int, completion_tokens: int) -> Optional[float]:
    prices = PRICE_PER_MILLION.get(str(model or ""))
    if prices is None:
        return None
    full_input = max(0, prompt_tokens - cached_tokens)
    cost = (full_input * prices[0] + cached_tokens * prices[1] + completion_tokens * prices[2]) / 1_000_000
    return round(cost, 6)


def _box_cost(box: Dict[str, Any]) -> Optional[float]:
    """Sum of per-model estimates; ``None`` when any model that used tokens has no price."""
    total = 0.0
    for model, entry in box["by_model"].items():
        tokens = entry["prompt_tokens"] + entry["completion_tokens"]
        if not tokens:
            continue
        cost = estimate_cost_usd(model, entry["prompt_tokens"], entry["cached_tokens"], entry["completion_tokens"])
        if cost is None:
            return None
        total += cost
    return round(total, 6)


def summarise(box: Dict[str, Any], *, latency_ms: int, outcome: str, error_type: Optional[str],
              fallback_model: Optional[str]) -> Dict[str, Any]:
    """The usage record stored on a step or a run: counts and timings only."""
    models: List[str] = list(box.get("models") or [])
    model = models[0] if models else fallback_model
    any_calls = box["calls"] or box["embedding_calls"]
    return {
        "provider": box.get("provider"),
        "model": model,
        "models": models,
        "calls": box["calls"],
        "failed_calls": box["failed_calls"],
        "retries": box["retries"],
        "prompt_tokens": box["prompt_tokens"],
        "cached_tokens": box["cached_tokens"],
        "completion_tokens": box["completion_tokens"],
        "embedding_calls": box["embedding_calls"],
        "embedding_tokens": box["embedding_tokens"],
        "latency_ms": latency_ms,
        "call_latency_ms": box["call_latency_ms"],
        "outcome": outcome,
        "error_type": error_type,
        "error_types": list(box["error_types"]),
        "estimated_cost_usd": _box_cost(box) if any_calls else 0.0,
        "stages": dict(box.get("stages") or {}),
    }


async def in_stage(name: str, awaitable: Awaitable[T]) -> T:
    """Await ``awaitable`` inside ``stage(name)``; the coroutine body runs in the stage."""
    with stage(name):
        return await awaitable
