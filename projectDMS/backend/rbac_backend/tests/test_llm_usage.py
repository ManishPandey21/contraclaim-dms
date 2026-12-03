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


# --------------------------------------------------------------------------- #
# M0 follow-up: calls made by the run pipeline itself, failures, retries,
# embeddings, nesting and per-stage attribution.


def test_nested_captures_each_count_the_call_and_stages_file_under_the_parent() -> None:
    with llm_usage.capture() as outer:
        with llm_usage.stage("strategy"):
            llm_usage.record("openai", "gpt-4o-mini", _usage(100, 10, 0), latency_ms=40)
        with llm_usage.capture() as inner:
            llm_usage.record("openai", "gpt-4o", _usage(1000, 200, 0), latency_ms=900, retries=1)
    assert outer["calls"] == 2 and inner["calls"] == 1
    assert outer["retries"] == 1 and inner["retries"] == 1 and outer["call_latency_ms"] == 940
    summary = llm_usage.summarise(outer, latency_ms=1000, outcome="ok", error_type=None, fallback_model=None)
    assert summary["stages"]["strategy"]["calls"] == 1
    assert summary["stages"]["strategy"]["model"] == "gpt-4o-mini"
    # Mixed models are priced per model, not at the first model's rate.
    expected = llm_usage.estimate_cost_usd("gpt-4o-mini", 100, 0, 10) + llm_usage.estimate_cost_usd(
        "gpt-4o", 1000, 0, 200
    )
    assert summary["estimated_cost_usd"] == round(expected, 6)
    assert summary["models"] == ["gpt-4o-mini", "gpt-4o"]


def test_a_model_without_a_price_makes_the_total_unknown_not_an_undercount() -> None:
    with llm_usage.capture() as box:
        llm_usage.record("openai", "gpt-4o", _usage(100, 10, 0))
        llm_usage.record("openai", "unpriced-model", _usage(100, 10, 0))
    summary = llm_usage.summarise(box, latency_ms=1, outcome="ok", error_type=None, fallback_model=None)
    assert summary["estimated_cost_usd"] is None


def test_a_failed_call_records_its_type_retries_and_latency_only() -> None:
    with llm_usage.capture() as box:
        llm_usage.record_failure("openai", "gpt-4o", "APITimeoutError", latency_ms=30000, retries=2)
        llm_usage.record_failure("openai", "text-embedding-3-small", "RateLimitError", kind="embedding")
    summary = llm_usage.summarise(
        box, latency_ms=30001, outcome="error", error_type="APITimeoutError", fallback_model=None
    )
    assert summary["failed_calls"] == 2 and summary["calls"] == 0 and summary["retries"] == 2
    assert summary["error_types"] == ["APITimeoutError", "embedding:RateLimitError"]
    assert summary["call_latency_ms"] == 30000 and summary["estimated_cost_usd"] == 0.0


class _Raw:
    def __init__(self, parsed, retries):
        self._parsed, self.retries_taken = parsed, retries

    def parse(self):
        return self._parsed


def _client(create):
    resource = SimpleNamespace(create=None, with_raw_response=SimpleNamespace(create=create))
    return SimpleNamespace(chat=SimpleNamespace(completions=resource), embeddings=resource)


def _offline_config():
    from rbac_backend.config.document_processing_config import DocumentProcessingConfig

    return DocumentProcessingConfig(openai_api_key=None, ai_enabled=False)


async def test_the_generator_records_tokens_latency_and_the_clients_retries() -> None:
    from rbac_backend.retrieval.generator import LLMGenerator

    async def create(**kwargs):
        completion = SimpleNamespace(
            usage=_usage(700, 50, 0),
            choices=[SimpleNamespace(message=SimpleNamespace(content="SECRET-OUTPUT-TEXT"))],
        )
        return _Raw(completion, retries=2)

    generator = LLMGenerator(_offline_config())
    generator._client = _client(create)
    with llm_usage.capture() as box:
        assert await generator.generate("SECRET-PROMPT-TEXT", model="gpt-4o-mini") == "SECRET-OUTPUT-TEXT"
    summary = llm_usage.summarise(box, latency_ms=1, outcome="ok", error_type=None, fallback_model=None)
    assert summary["calls"] == 1 and summary["retries"] == 2 and summary["prompt_tokens"] == 700
    assert summary["model"] == "gpt-4o-mini" and summary["call_latency_ms"] >= 0
    assert "SECRET" not in json.dumps(summary)


async def test_a_generator_failure_is_counted_with_its_type_and_never_its_message() -> None:
    from rbac_backend.retrieval.generator import LLMGenerator

    class APIConnectionError(Exception):
        pass

    async def create(**kwargs):
        raise APIConnectionError("upstream echoed SECRET-PROMPT-TEXT and key sk-should-not-appear")

    generator = LLMGenerator(_offline_config())
    generator._client = _client(create)
    with llm_usage.capture() as box:
        text = await generator.generate("SECRET-PROMPT-TEXT")
    assert text.startswith("Answer unavailable")  # the fallback, as before
    summary = llm_usage.summarise(box, latency_ms=1, outcome="error", error_type=None, fallback_model=None)
    assert summary["failed_calls"] == 1 and summary["error_types"] == ["APIConnectionError"]
    assert "SECRET" not in json.dumps(summary) and "sk-should" not in json.dumps(summary)


async def test_a_step_whose_provider_failed_reports_the_provider_error_not_the_parse_error() -> None:
    async def llm(prompt, max_tokens):
        # What LLMGenerator does on a provider failure: record it, return fallback text.
        llm_usage.record_failure("openai", "gpt-4o", "APITimeoutError", latency_ms=5)
        return "Answer unavailable: ..."

    result = await _run(llm)
    assert result.degraded and result.usage["error_type"] == "APITimeoutError"
    assert result.usage["failed_calls"] == 1


async def test_embeddings_record_tokens_and_cost_under_their_own_counters() -> None:
    from rbac_backend.retrieval.embeddings import EmbeddingClient

    async def create(**kwargs):
        response = SimpleNamespace(
            data=[SimpleNamespace(embedding=[0.1, 0.2]) for _ in kwargs["input"]],
            usage=SimpleNamespace(prompt_tokens=120, total_tokens=120),
        )
        return _Raw(response, retries=0)

    client = EmbeddingClient(_offline_config())
    client._client = _client(create)
    with llm_usage.capture() as box:
        vectors = await client.embed(["SECRET-QUERY"], model="text-embedding-3-small")
    assert len(vectors) == 1
    summary = llm_usage.summarise(box, latency_ms=1, outcome="ok", error_type=None, fallback_model=None)
    assert summary["embedding_calls"] == 1 and summary["embedding_tokens"] == 120 and summary["calls"] == 0
    assert summary["estimated_cost_usd"] == llm_usage.estimate_cost_usd("text-embedding-3-small", 120, 0, 0)
    assert "SECRET" not in json.dumps(summary)


async def test_the_compose_run_stores_the_pipelines_own_usage_by_stage(monkeypatch) -> None:
    """End to end: Bench compose, then the run pipeline. Calls the pipeline makes
    outside any skill step (here the context stage's retrieval) land on the run,
    per stage; skill-step calls stay on their steps and are not double counted."""
    from rbac_backend.models.letter_drafting import DraftRun
    from rbac_backend.services.letter_drafting import service as service_module
    from rbac_backend.tests import test_letter_bench_service as harness

    class _RecordingLLM(harness.StubLLM):
        async def __call__(self, prompt: str, max_tokens: int) -> str:
            llm_usage.record("openai", "gpt-4o", _usage(300, 60, 0), latency_ms=10)
            return await super().__call__(prompt, max_tokens)

    service, db, _ = harness._bench(monkeypatch, _RecordingLLM(analysis={"assertions": []}))
    stub_builder = service_module.DraftContextBuilder

    class _RetrievingContextBuilder(stub_builder):
        async def build(self, letter, request, current_user):
            llm_usage.record(
                "openai", "text-embedding-3-small", SimpleNamespace(prompt_tokens=40), kind="embedding", latency_ms=3
            )
            llm_usage.record_failure("openai", "gpt-4o-mini", "RateLimitError", latency_ms=7, retries=2)
            return await super().build(letter, request, current_user)

    monkeypatch.setattr(service_module, "DraftContextBuilder", _RetrievingContextBuilder)
    letter_id = await harness._opened(service)
    bench = await harness._composed(service, letter_id)
    doc = next(d for d in db.letter_draft_runs.docs if d["run_id"] == bench.board.draft_run_id)
    usage = DraftRun(**doc).model_usage
    assert usage is not None
    assert usage["embedding_calls"] == 1 and usage["embedding_tokens"] == 40
    assert usage["failed_calls"] == 1 and usage["retries"] == 2 and usage["error_types"] == ["RateLimitError"]
    assert usage["calls"] == 0  # the skill steps' chat calls are on the steps, not here
    assert usage["stages"]["context"]["embedding_calls"] == 1
    assert usage["latency_ms"] >= 0 and usage["outcome"] == "error"
    steps = [s for s in db.letter_skill_steps.docs if s.get("usage")]
    assert steps and all(s["usage"]["embedding_calls"] == 0 for s in steps)
    assert sum(s["usage"]["calls"] for s in steps) >= 1
    assert harness.LETTER_TEXT[:40] not in json.dumps(usage)
