"""Run one skill step.

A step = one skill version applied, for one role, to one target, producing one
structured output. The executor:

- renders the task template, THEN attaches the compiled skill block,
- calls the model in strict mode (a model failure raises, it never returns a
  canned sentence that could be mistaken for content),
- parses and validates the reply against the output schema we own,
- on any failure uses the caller's deterministic fallback and marks the step
  ``degraded`` so the gap reaches a human.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Optional, get_args, get_origin

from pydantic import BaseModel, ValidationError

from ...core.openai_models import DEFAULT_CHAT_MODEL
from ...models.letter_bench import OUTPUT_SCHEMAS
from ...models.skill import SkillVersion
from ..letter_drafting.prompts import PromptRegistry, render_prompt
from .compiler import CompiledSkill, attach_skill_block, compile_skill

logger = logging.getLogger(__name__)

LLMCallable = Callable[[str, int], Awaitable[str]]
FALLBACK_SENTINEL = "Answer unavailable"
DEFAULT_SKILL_MODEL = DEFAULT_CHAT_MODEL
# The reply is one JSON object, so a reply cut off at the limit is lost whole.
# gpt-6.1-terra needs up to 1,900 tokens for a letter of six points, and more for
# a longer one. Only tokens actually written are paid for.
STEP_REPLY_TOKENS = 8000
# At about 80 tokens a second, a reply of that length needs more than the usual 60.
STEP_TIMEOUT_SECONDS = 180.0


class SkillStepError(RuntimeError):
    pass


@dataclass
class ExecutionResult:
    output: Dict[str, Any]
    degraded: bool
    error: Optional[str]
    model: Optional[str]
    compiled: CompiledSkill
    prompt_version: int


def canonical_hash(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def step_input_hash(
    *, skill_key: str, skill_hash: str, role: str, overlay_key: str, schema_key: str, inputs: Dict[str, Any]
) -> str:
    """Identity of a step's inputs; equal hashes mean the cached step can be reused."""
    return canonical_hash(
        {
            "skill_key": skill_key,
            "skill_hash": skill_hash,
            "role": role,
            "overlay_key": overlay_key,
            "schema_key": schema_key,
            "inputs": inputs,
        }
    )


def parse_json_object(raw: str) -> Dict[str, Any]:
    text = (raw or "").strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise SkillStepError("Model reply did not contain a JSON object")
    try:
        value = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise SkillStepError(f"Model reply was not valid JSON: {exc.msg}") from exc
    if not isinstance(value, dict):
        raise SkillStepError("Model reply was not a JSON object")
    return value


def _nested_model(annotation: Any) -> Optional[type[BaseModel]]:
    """The model inside ``List[X]``, ``Optional[X]`` or ``X`` itself, if there is one."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for argument in get_args(annotation):
        found = _nested_model(argument)
        if found is not None:
            return found
    return None


def output_keys_text(schema: type[BaseModel], indent: str = "") -> str:
    """Every key the reply is validated against, the keys of nested objects included.

    A nested object used to be named by its class only. The model then had to
    guess its keys, and a wrong guess failed validation of the whole reply.
    """
    lines = []
    for name, info in schema.model_fields.items():
        nested = _nested_model(info.annotation)
        required = " (required)" if info.is_required() else ""
        if nested is None:
            annotation = str(info.annotation).replace("typing.", "")
            lines.append(f"{indent}- {name}{required}: {annotation}")
            continue
        many = get_origin(info.annotation) is list
        shape = "a list of objects, each with exactly these keys" if many else "an object with exactly these keys"
        lines.append(f"{indent}- {name}{required}: {shape}:")
        lines.append(output_keys_text(nested, indent + "  "))
    return "\n".join(lines)


def _correction(exc: Exception) -> str:
    """What was wrong with a reply, by place and rule only.

    The model's own values are left out: they can repeat the incoming letter,
    which must not re-enter the prompt outside its untrusted block.
    """
    if isinstance(exc, ValidationError):
        problems = "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['type']}" for item in exc.errors()[:10]
        )
    else:
        problems = "the reply was not one JSON object"
    return (
        "\n\nYour previous reply could not be used: " + problems + ". "
        "Return the whole JSON object again, with exactly the keys listed under OUTPUT."
    )


async def _default_llm(prompt: str, max_tokens: int) -> str:
    # Imported lazily: constructing the generator builds an API client.
    from ...config.document_processing_config import DocumentProcessingConfig
    from ...retrieval.generator import LLMGenerator

    generator = LLMGenerator(
        DocumentProcessingConfig(openai_model=DEFAULT_SKILL_MODEL, openai_timeout=STEP_TIMEOUT_SECONDS)
    )
    reply = await generator.generate(prompt, max_tokens=max_tokens, model=DEFAULT_SKILL_MODEL)
    if not reply or reply.startswith(FALLBACK_SENTINEL):
        # LLMGenerator swallows provider errors into a canned sentence. For
        # drafting content that sentence must never be treated as output.
        raise SkillStepError("Language model unavailable")
    return reply


class SkillExecutor:
    def __init__(
        self,
        prompt_registry: PromptRegistry,
        llm: Optional[LLMCallable] = None,
        model_name: str = DEFAULT_SKILL_MODEL,
    ) -> None:
        self.prompt_registry = prompt_registry
        self.llm = llm or _default_llm
        self.model_name = model_name

    async def run(
        self,
        *,
        version: SkillVersion,
        role: str,
        prompt_key: str,
        payload: Dict[str, str],
        fallback: Callable[[], BaseModel],
        schema_key: Optional[str] = None,
        overlay_text: Optional[str] = None,
        max_tokens: int = STEP_REPLY_TOKENS,
        skip_llm: Optional[str] = None,
    ) -> ExecutionResult:
        """``skip_llm`` (a reason) runs the deterministic fallback without calling
        the model at all, and records the reason on the degraded step."""
        schema_key = schema_key or version.manifest.output_schema_key
        schema = OUTPUT_SCHEMAS.get(schema_key)
        if schema is None:
            raise SkillStepError(f"Unknown output schema {schema_key}")
        compiled = compile_skill(version, role, overlay_text=overlay_text)
        record = await self.prompt_registry.get_enabled(prompt_key)
        payload = {**payload, "role": role, "output_keys": output_keys_text(schema)}
        error: Optional[str] = None
        output: Optional[BaseModel] = None
        try:
            if skip_llm:
                raise SkillStepError(skip_llm)
            prompt = attach_skill_block(render_prompt(record, payload), compiled)
            raw = await self.llm(prompt, max_tokens)
            try:
                output = schema.model_validate(parse_json_object(raw))
            except (SkillStepError, ValidationError) as unusable:
                # The model answered, but not in the agreed form: ask once more.
                raw = await self.llm(prompt + _correction(unusable), max_tokens)
                output = schema.model_validate(parse_json_object(raw))
        except (SkillStepError, ValidationError, KeyError, IndexError) as exc:
            error = f"{type(exc).__name__}: {str(exc)[:300]}"
        except Exception as exc:  # provider/network failure
            logger.warning("skill step %s failed: %s", version.skill_key, exc)
            error = f"{type(exc).__name__}: {str(exc)[:300]}"
        degraded = output is None
        if output is None:
            output = fallback()
        return ExecutionResult(
            output=output.model_dump(mode="json"),
            degraded=degraded,
            error=error,
            model=None if degraded else self.model_name,
            compiled=compiled,
            prompt_version=record.version,
        )


__all__ = [
    "ExecutionResult",
    "LLMCallable",
    "SkillExecutor",
    "SkillStepError",
    "canonical_hash",
    "parse_json_object",
    "step_input_hash",
]
