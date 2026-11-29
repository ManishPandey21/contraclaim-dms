"""M0: every Bench model call records usage, latency, outcome and estimated cost.

Counts and timings only: the record must never carry prompt or output text.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from rbac_backend.services import llm_usage
from rbac_backend.services.letter_drafting.prompts import PromptRegistry
from rbac_backend.services.skills.executor import SkillExecutor
from rbac_backend.services.skills.system_skills import system_skill_versions
from rbac_backend.models.letter_bench import ReplyParagraphOutput


def _usage(prompt=1000, completion=200, cached=400):
    return SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion,
                           prompt_tokens_details=SimpleNamespace(cached_tokens=cached))


def test_record_outside_a_capture_is_a_no_op() -> None:
    llm_usage.record("openai", "gpt-4o", _usage())  # must not raise or leak


def test_capture_sums_calls_and_estimates_cost() -> None:
    with llm_usage.capture() as box:
        llm_usage.record("openai", "gpt-4o", _usage())
        llm_usage.record("openai", "gpt-4o", _usage(500, 100, 0))
    summary = llm_usage.summarise(box, latency_ms=1234, outcome="ok", error_type=None, fallback_model="gpt-4o")
    assert summary["calls"] == 2 and summary["prompt_tokens"] == 1500
    assert summary["cached_tokens"] == 400 and summary["completion_tokens"] == 300
    # (1100 x 2.50 + 400 x 1.25 + 300 x 10.00) / 1e6
    assert summary["estimated_cost_usd"] == round((1100 * 2.5 + 400 * 1.25 + 300 * 10) / 1e6, 6)
    assert summary["provider"] == "openai" and summary["model"] == "gpt-4o" and summary["latency_ms"] == 1234


def test_an_unpriced_model_gets_no_estimate() -> None:
    assert llm_usage.estimate_cost_usd("some-other-model", 10, 0, 10) is None


def _letters_skill():
    return next(v for v in system_skill_versions() if v.skill_key == "indian-infra-contract-letters")


async def _run(llm, **kwargs):
    executor = SkillExecutor(PromptRegistry(None), llm=llm)
    return await executor.run(
        version=_letters_skill(), role="employer", prompt_key="letter_drafting.v3.compose",
        payload={"verdict_label": "Rejected", "direction": "None given.", "assertion": "SECRET-ASSERTION-TEXT",
                 "clause_check": "none", "evaluation": "None.", "sources": "none"},
        fallback=lambda: ReplyParagraphOutput(text="fallback"), schema_key="reply_paragraph.v1", **kwargs,
    )


async def test_a_successful_step_records_tokens_latency_and_no_text() -> None:
    async def llm(prompt, max_tokens):
        llm_usage.record("openai", "gpt-4o", _usage())
        return json.dumps({"text": "SECRET-OUTPUT-TEXT", "clause_refs": []})

    result = await _run(llm)
    usage = result.usage
    assert usage["outcome"] == "ok" and usage["calls"] == 1 and usage["prompt_tokens"] == 1000
    assert usage["latency_ms"] >= 0 and usage["estimated_cost_usd"] > 0
    assert "SECRET" not in json.dumps(usage)


async def test_a_provider_failure_records_the_error_type_not_the_message() -> None:
    async def llm(prompt, max_tokens):
        raise RuntimeError("upstream said: api key sk-should-not-appear")

    result = await _run(llm)
    assert result.degraded and result.usage["outcome"] == "degraded"
    assert result.usage["error_type"] == "RuntimeError" and "sk-should-not-appear" not in json.dumps(result.usage)
    assert result.usage["calls"] == 0 and result.usage["estimated_cost_usd"] == 0.0


async def test_a_skipped_step_makes_no_call_and_says_so() -> None:
    async def llm(prompt, max_tokens):  # pragma: no cover - must not be called
        raise AssertionError("called")

    result = await _run(llm, skip_llm="Held document")
    assert result.usage["outcome"] == "skipped" and result.usage["calls"] == 0 and result.usage["model"] is None
