"""Model names and call settings after OpenAI retired the GPT-4 family.

GPT-4 and GPT-3.5 stopped on 23 October 2026; GPT-4o and GPT-4.1 stop on
14 January 2027. The replacements refuse ``max_tokens``, and refuse any
temperature but the default unless reasoning is switched off, so both the name
and the settings of every call have to change together.
"""

import ast
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from rbac_backend.config.document_processing_config import DocumentProcessingConfig
from rbac_backend.core.constants import OPENAI_MODELS
from rbac_backend.core.openai_models import (
    DEFAULT_CHAT_MODEL,
    LIGHT_CHAT_MODEL,
    PLAN_REPLY_TOKENS,
    chat_settings,
    current_model,
    responses_settings,
)

PACKAGE = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "retired",
    [
        "gpt-4o",
        "gpt-4o-2024-08-06",
        "gpt-4.1",
        "gpt-4",
        "gpt-4-0613",
        "gpt-4-1106-preview",
        "gpt-4-turbo",
        "gpt-4-turbo-2024-04-09",
        " GPT-4o ",
    ],
)
def test_a_retired_model_name_becomes_the_default_model(retired):
    assert current_model(retired) == DEFAULT_CHAT_MODEL


@pytest.mark.parametrize(
    "retired",
    ["gpt-4o-mini", "gpt-4o-mini-2024-07-18", "gpt-4.1-mini-2025-04-14", "gpt-4.1-nano", "gpt-3.5-turbo"],
)
def test_a_retired_small_model_becomes_the_light_model(retired):
    assert current_model(retired) == LIGHT_CHAT_MODEL


@pytest.mark.parametrize("name", [None, "", "  "])
def test_a_missing_model_name_becomes_the_default_model(name):
    assert current_model(name) == DEFAULT_CHAT_MODEL


@pytest.mark.parametrize(
    "name",
    ["gpt-6-luna", "gpt-6.1-terra", "grok-4", "text-embedding-3-small", "gpt-4o-transcribe"],
)
def test_any_other_model_name_is_left_alone(name):
    assert current_model(name) == name


def test_new_models_get_the_settings_they_accept():
    assert chat_settings("gpt-4o", max_tokens=900, temperature=0.2) == {
        "model": DEFAULT_CHAT_MODEL,
        "max_completion_tokens": 900,
        "reasoning_effort": "none",
        "temperature": 0.2,
    }
    assert responses_settings("gpt-4o", max_tokens=900, temperature=0.1) == {
        "model": DEFAULT_CHAT_MODEL,
        "max_output_tokens": 900,
        "reasoning": {"effort": "none"},
        "temperature": 0.1,
    }


def test_another_provider_s_model_keeps_the_older_settings():
    assert chat_settings("grok-4", max_tokens=900, temperature=0.2) == {
        "model": "grok-4",
        "max_tokens": 900,
        "temperature": 0.2,
    }
    assert responses_settings("grok-4", max_tokens=900, temperature=0.2) == {
        "model": "grok-4",
        "max_output_tokens": 900,
        "temperature": 0.2,
    }


def test_a_retired_name_in_the_server_settings_does_not_reach_the_config(monkeypatch):
    monkeypatch.setenv("PYDANTIC_AI_MODEL", "gpt-4o-mini")
    config = DocumentProcessingConfig(openai_model="gpt-4.1")
    assert config.openai_model == DEFAULT_CHAT_MODEL
    assert config.pydantic_ai_model == LIGHT_CHAT_MODEL


def test_a_retired_arbitration_model_setting_is_replaced(monkeypatch):
    from rbac_backend.services.arbitration_drafting.agents.llm import resolve_llm_model
    from rbac_backend.services.arbitration_drafting.llm_generator import resolve_draft_model

    monkeypatch.setenv("ARBITRATION_DRAFT_MODEL", "gpt-4o")
    monkeypatch.setenv("ARBITRATION_AGENT_MODEL", "gpt-4o-mini")
    assert resolve_draft_model() == DEFAULT_CHAT_MODEL
    assert resolve_llm_model() == LIGHT_CHAT_MODEL
    assert resolve_draft_model({"draft_model": "gpt-6-luna"}) == "gpt-6-luna"


@pytest.mark.asyncio
async def test_a_retired_name_stored_in_the_database_is_replaced():
    from rbac_backend.services.llm_config_service import LLMConfigService

    class Settings:
        async def find_one(self, _query):
            return {"drafter_model": "gpt-4o", "reviewer_model": "gpt-4o-mini", "plan_model": "gpt-4.1"}

    config = await LLMConfigService({"app_settings": Settings()}).get_config()
    assert config.drafter_model == config.plan_model == DEFAULT_CHAT_MODEL
    assert config.reviewer_model == LIGHT_CHAT_MODEL
    assert DEFAULT_CHAT_MODEL in config.available_models
    assert all(current_model(name) == name for name in config.available_models)


@pytest.mark.asyncio
async def test_the_shared_generator_sends_settings_the_model_accepts():
    from rbac_backend.retrieval.generator import LLMGenerator

    sent = {}

    async def create(**kwargs):
        sent.update(kwargs)
        message = SimpleNamespace(content="ok")
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    generator = LLMGenerator(DocumentProcessingConfig(openai_api_key=None))
    generator._client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    assert await generator.generate("prompt", max_tokens=700, model="gpt-4o") == "ok"
    sent.pop("messages")
    assert sent == chat_settings(DEFAULT_CHAT_MODEL, max_tokens=700, temperature=0.2)


def test_the_library_clients_switch_reasoning_off_for_the_new_models():
    """Their settings are built by LangChain and PydanticAI, not ``chat_settings``."""
    from rbac_backend.services.contract_categorizer import LLMService
    from rbac_backend.services.pydantic_ai_service import PydanticAIService

    categorizer = LLMService(
        SimpleNamespace(OPENAI_API_KEY="test-key", OPENAI_RESPONSES_MODEL="gpt-4.1")
    )
    assert categorizer._client.model_name == DEFAULT_CHAT_MODEL
    assert categorizer._client.reasoning_effort == "none"

    config = DocumentProcessingConfig(openai_api_key="test-key", openai_model="gpt-4o")
    config.use_pydantic_ai = True
    service = PydanticAIService(config)
    assert service._agent.model.model_name == DEFAULT_CHAT_MODEL
    assert service._agent.model_settings["openai_reasoning_effort"] == "none"


def test_deep_planning_uses_a_current_model():
    assert OPENAI_MODELS["chat"] == DEFAULT_CHAT_MODEL
    assert OPENAI_MODELS["responses"] == DEFAULT_CHAT_MODEL


def _sets_its_own_model_or_limit(source: str) -> bool:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith(
            ("completions.create", "responses.create")
        ):
            if {k.arg for k in node.keywords} & {"model", "max_tokens", "temperature"}:
                return True
    return False


def test_no_code_names_a_retired_model_or_builds_its_own_call_settings():
    """A new call site has to take its name and settings from ``openai_models``."""
    retired = re.compile(r"[\"'](?:gpt-4|gpt-3\.5)[^\"']*[\"']")
    offenders = []
    for path in PACKAGE.rglob("*.py"):
        relative = path.relative_to(PACKAGE)
        if relative.parts[0] in {"tests", "manual"} or relative.as_posix() == "core/openai_models.py":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if retired.search(text) or ("s.create(" in text and _sets_its_own_model_or_limit(text)):
            offenders.append(relative.as_posix())
    assert offenders == []


def test_both_drafting_paths_leave_the_plan_room_to_finish() -> None:
    """2 Jan 2027: every plan gpt-6-luna wrote was cut off at the old limit of 1,800."""
    assert PLAN_REPLY_TOKENS >= 4000
    for name in ("services/letter_drafting/generator.py", "ai_workflows/langgraph/letter_pipeline.py"):
        text = (PACKAGE / name).read_text(encoding="utf-8")
        assert "max_tokens=PLAN_REPLY_TOKENS" in text and "max_tokens=1800" not in text, name
