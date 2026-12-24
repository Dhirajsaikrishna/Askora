"""Async HTTP client for local Ollama embeddings (/api/embed) and chat (/api/chat).

Includes explicit timeouts, bounded exponential backoff retries, and clean
503 errors if Ollama is unreachable.
"""

import logging

import httpx

from app.core.config import Settings
from app.core.errors import AppError
from app.services.health import retry_with_backoff

logger = logging.getLogger(__name__)

# Small batch size prevents Ollama /api/embed ReadTimeout on CPU when chunks are large tables.
_EMBED_BATCH_SIZE = 4


async def embed_texts(texts: list[str], settings: Settings) -> list[list[float]]:
    """Compute vector embeddings for a list of strings using Ollama /api/embed."""
    if not texts:
        return []

    url = f"{settings.ollama_base_url}/api/embed"
    all_embeddings: list[list[float]] = []

    for start in range(0, len(texts), _EMBED_BATCH_SIZE):
        batch = texts[start : start + _EMBED_BATCH_SIZE]
        payload = {
            "model": settings.ollama_embed_model,
            "input": batch,
            "options": {"num_ctx": 8192},
            "truncate": True,
        }

        async def _call_embed() -> httpx.Response:
            async with httpx.AsyncClient(
                timeout=settings.ollama_embed_timeout_seconds
            ) as client:
                response = await client.post(url, json=payload)
                response.raise_for_status()
                return response

        try:
            response = await retry_with_backoff(
                _call_embed,
                max_retries=settings.ollama_max_retries,
                retryable_exceptions=(OSError, TimeoutError, httpx.RequestError),
            )
            data = response.json()
            batch_embeddings = data.get("embeddings")
            if not isinstance(batch_embeddings, list) or len(batch_embeddings) != len(batch):
                raise ValueError("Unexpected /api/embed response shape from Ollama.")
            for vec in batch_embeddings:
                if not isinstance(vec, list) or len(vec) != settings.ollama_embed_dimensions:
                    raise ValueError(
                        f"Expected {settings.ollama_embed_dimensions}-dim embedding vector."
                    )
                all_embeddings.append([float(x) for x in vec])
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "Ollama /api/embed returned HTTP %s", exc.response.status_code
            )
            raise AppError(
                status_code=503,
                code="OLLAMA_UNAVAILABLE",
                message="Local embedding service returned an error.",
            ) from exc
        except (httpx.RequestError, OSError, TimeoutError, ValueError) as exc:
            logger.warning("Ollama /api/embed failed: %s", type(exc).__name__)
            raise AppError(
                status_code=503,
                code="OLLAMA_UNAVAILABLE",
                message="Local embedding service (Ollama) is currently unavailable.",
            ) from exc

    return all_embeddings


async def chat_completion(
    messages: list[dict[str, str]],
    settings: Settings,
    *,
    response_format: dict | None = None,
    timeout_seconds: float | None = None,
    num_ctx: int = 4096,
    num_predict: int | None = None,
) -> str:
    """Generate a non-streaming completion from Ollama /api/chat."""
    url = f"{settings.ollama_base_url}/api/chat"
    options: dict[str, object] = {
        "temperature": 0.0,
        "num_ctx": num_ctx,
    }
    if num_predict is not None:
        options["num_predict"] = num_predict

    payload: dict[str, object] = {
        "model": settings.ollama_llm_model,
        "messages": messages,
        "stream": False,
        "options": options,
    }
    if response_format is not None:
        payload["format"] = response_format

    effective_timeout = timeout_seconds or settings.ollama_chat_timeout_seconds

    async def _call_chat() -> httpx.Response:
        async with httpx.AsyncClient(timeout=effective_timeout) as client:
            response = await client.post(url, json=payload)
            response.raise_for_status()
            return response

    try:
        response = await retry_with_backoff(
            _call_chat,
            max_retries=settings.ollama_max_retries,
            retryable_exceptions=(OSError, TimeoutError, httpx.RequestError),
        )
        data = response.json()
        message = data.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), str):
            raise ValueError("Unexpected /api/chat response shape from Ollama.")
        return message["content"].strip()
    except httpx.HTTPStatusError as exc:
        logger.warning("Ollama /api/chat returned HTTP %s", exc.response.status_code)
        raise AppError(
            status_code=503,
            code="OLLAMA_UNAVAILABLE",
            message="Local LLM service returned an error.",
        ) from exc
    except (httpx.RequestError, OSError, TimeoutError, ValueError) as exc:
        logger.warning("Ollama /api/chat failed: %s", type(exc).__name__)
        raise AppError(
            status_code=503,
            code="OLLAMA_UNAVAILABLE",
            message="Local LLM service (Ollama) is currently unavailable.",
        ) from exc
