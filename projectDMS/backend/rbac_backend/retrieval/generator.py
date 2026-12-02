from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional, Tuple

from ..config.document_processing_config import DocumentProcessingConfig
from ..services import llm_usage

logger = logging.getLogger(__name__)


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


async def _create_with_retry_count(
    resource: Any, kwargs: Dict[str, Any]
) -> Tuple[Any, int]:
    """Call ``resource.create`` and report how many retries the client took.

    The OpenAI client retries transient failures itself and hides that from the
    parsed result; its raw-response wrapper exposes ``retries_taken``. A client
    without that wrapper (a test double) is called directly and reports 0.
    """
    raw_api = getattr(resource, "with_raw_response", None)
    if raw_api is not None and callable(getattr(raw_api, "create", None)):
        raw = await raw_api.create(**kwargs)
        return raw.parse(), int(getattr(raw, "retries_taken", 0) or 0)
    return await resource.create(**kwargs), 0


class LLMGenerator:
    """Small wrapper for answer drafting with an offline fallback."""

    def __init__(self, config: DocumentProcessingConfig):
        self.config = config
        self._client = None
        self._model = config.openai_model
        self._initialize()

    def _initialize(self) -> None:
        if not self.config.openai_api_key:
            logger.info("LLM generator running in offline mode (no API key)")
            return
        try:
            from openai import AsyncOpenAI  # type: ignore

            self._client = AsyncOpenAI(
                api_key=self.config.openai_api_key, timeout=self.config.openai_timeout
            )
        except Exception as exc:  # pragma: no cover - best-effort init
            logger.warning("Failed to initialize AsyncOpenAI client: %s", exc)
            self._client = None

    @property
    def available(self) -> bool:
        """True when a live LLM client is configured; False in offline fallback mode."""
        return self._client is not None

    async def generate(
        self, prompt: str, max_tokens: int = 512, model: Optional[str] = None
    ) -> str:
        if self._client:
            chosen = model or self._model
            started = time.perf_counter()
            retries = 0
            try:
                kwargs = dict(
                    model=chosen,
                    messages=[
                        {
                            "role": "system",
                            "content": "You are a precise contract assistant. Keep responses grounded in provided context.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                    max_tokens=max_tokens,
                    temperature=0.2,
                )
                completion, retries = await _create_with_retry_count(
                    self._client.chat.completions, kwargs
                )
                llm_usage.record(
                    "openai",
                    chosen,
                    getattr(completion, "usage", None),
                    latency_ms=_elapsed_ms(started),
                    retries=retries,
                )
                content = completion.choices[0].message.content
                return content or ""
            except Exception as exc:  # pragma: no cover - external call
                llm_usage.record_failure(
                    "openai",
                    chosen,
                    type(exc).__name__,
                    latency_ms=_elapsed_ms(started),
                    retries=retries,
                )
                logger.warning(
                    "LLM generation failed, using fallback: %s", type(exc).__name__
                )
        return self._fallback(prompt)

    def _fallback(self, prompt: str) -> str:
        return (
            "Answer unavailable: the language model could not generate a grounded "
            "response from the retrieved contract context. Please retry when the AI "
            "service is available; do not treat this as legal or contractual advice."
        )
