from __future__ import annotations

import hashlib
import logging
import time
from typing import Any, List, Optional

from ..config.document_processing_config import DocumentProcessingConfig
from ..services import llm_usage
from .generator import _create_with_retry_count

logger = logging.getLogger(__name__)


class EmbeddingUnavailable(RuntimeError):
    """A strict caller asked for real embeddings and none could be produced."""


class EmbeddingClient:
    """Wrapper around OpenAI embeddings with a deterministic fallback.

    The fallback keeps tests and local development working without a network,
    and it is exactly why it must never certify anything: a hash is not an
    embedding. Callers whose output is *published as evidence* pass
    ``strict=True`` and get ``EmbeddingUnavailable`` instead of a fake vector.
    """

    def __init__(self, config: DocumentProcessingConfig):
        self.config = config
        self._client: Any = None
        self._model = config.openai_embedding_model
        self._initialize()

    def _initialize(self) -> None:
        if not self.config.openai_api_key:
            logger.info("Embedding client running in offline mode (no API key set)")
            return
        try:
            from openai import AsyncOpenAI  # type: ignore

            self._client = AsyncOpenAI(
                api_key=self.config.openai_api_key, timeout=self.config.openai_timeout
            )
        except Exception as exc:  # pragma: no cover - best-effort import
            logger.warning("Failed to initialize AsyncOpenAI client: %s", exc)
            self._client = None

    async def embed(
        self, texts: List[str], model: Optional[str] = None, *, strict: bool = False
    ) -> List[List[float]]:
        if not texts:
            return []

        chosen_model = model or self._model
        if strict and not self._client:
            raise EmbeddingUnavailable(
                "no embedding provider is configured; refusing the deterministic "
                "fallback for a strict caller"
            )
        if self._client:
            started = time.perf_counter()
            retries = 0
            try:
                response, retries = await _create_with_retry_count(
                    self._client.embeddings, {"model": chosen_model, "input": texts}
                )
                llm_usage.record(
                    "openai",
                    chosen_model,
                    getattr(response, "usage", None),
                    kind="embedding",
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    retries=retries,
                )
                vectors = [item.embedding for item in response.data]
                if strict and (
                    len(vectors) != len(texts) or any(not vector for vector in vectors)
                ):
                    raise EmbeddingUnavailable(
                        f"embedding provider returned {len(vectors)} usable vectors "
                        f"for {len(texts)} inputs"
                    )
                return vectors
            except EmbeddingUnavailable:
                raise
            except Exception as exc:  # pragma: no cover - external service
                llm_usage.record_failure(
                    "openai",
                    chosen_model,
                    type(exc).__name__,
                    kind="embedding",
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    retries=retries,
                )
                if strict:
                    raise EmbeddingUnavailable(f"embedding call failed: {exc}") from exc
                logger.warning(
                    "Embedding call failed, falling back to deterministic embedding: %s",
                    exc,
                )

        # Deterministic fallback to keep tests/local dev working without network
        return [self._fake_embedding(text) for text in texts]

    def _fake_embedding(self, text: str, dims: int = 64) -> List[float]:
        digest = hashlib.sha256(text.encode("utf-8", errors="ignore")).digest()
        values = list(digest[:dims])
        # map to [-1, 1]
        return [((v - 128) / 128.0) for v in values]
