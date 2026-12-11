"""Health and readiness checks for Neo4j and Ollama.

`/health/live` checks only that FastAPI itself is running.
`/health/ready` verifies both Neo4j and Ollama are reachable (with timeouts
and bounded exponential backoff retries) and that required Ollama models exist.
"""

import asyncio
from collections.abc import Awaitable, Callable
import logging
import time
from typing import Literal, TypeVar

import httpx
from neo4j import AsyncGraphDatabase
from neo4j.exceptions import AuthError, Neo4jError, ServiceUnavailable
from pydantic import BaseModel

from app.core.config import Settings

logger = logging.getLogger(__name__)

T = TypeVar("T")


class ServiceCheck(BaseModel):
    """Health result for a single downstream dependency."""

    status: Literal["ok", "unavailable"]
    latency_ms: float | None = None
    detail: str
    models_present: dict[str, bool] | None = None


class ReadinessResponse(BaseModel):
    """Response schema for GET /health/ready."""

    status: Literal["ready", "unavailable"]
    services: dict[str, ServiceCheck]


async def retry_with_backoff(
    operation: Callable[[], Awaitable[T]],
    max_retries: int,
    base_delay_seconds: float = 0.25,
    retryable_exceptions: tuple[type[BaseException], ...] = (
        OSError,
        TimeoutError,
        httpx.RequestError,
        ServiceUnavailable,
    ),
) -> T:
    """Run an async operation with bounded retries and exponential backoff.

    Example with max_retries=2: attempts at 0s, +0.25s, +0.50s (3 total tries).
    """
    attempt = 0
    while True:
        try:
            return await operation()
        except retryable_exceptions:
            if attempt >= max_retries:
                raise
            delay = base_delay_seconds * (2**attempt)
            attempt += 1
            await asyncio.sleep(delay)


def _model_is_available(configured_model: str, installed_names: set[str]) -> bool:
    """Match Ollama model tags, handling implicit `:latest` when no tag is given."""
    if configured_model in installed_names:
        return True
    if ":" not in configured_model and f"{configured_model}:latest" in installed_names:
        return True
    return False


async def check_neo4j(settings: Settings) -> ServiceCheck:
    """Verify Neo4j Bolt connectivity and authentication within configured timeout."""
    if not settings.neo4j_password.strip():
        return ServiceCheck(
            status="unavailable",
            detail="NEO4J_PASSWORD is not configured.",
        )

    started = time.perf_counter()

    async def _probe() -> None:
        driver = AsyncGraphDatabase.driver(
            settings.neo4j_uri,
            auth=(settings.neo4j_user, settings.neo4j_password),
            connection_timeout=settings.neo4j_connect_timeout_seconds,
        )
        try:
            await asyncio.wait_for(
                driver.verify_connectivity(),
                timeout=settings.neo4j_connect_timeout_seconds,
            )
        finally:
            await driver.close()

    try:
        await retry_with_backoff(_probe, max_retries=settings.neo4j_max_retries)
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        return ServiceCheck(
            status="ok",
            latency_ms=latency_ms,
            detail="Neo4j Bolt connection verified.",
        )
    except AuthError:
        logger.warning("Neo4j authentication failed during readiness check.")
        return ServiceCheck(
            status="unavailable",
            detail="Neo4j authentication failed. Verify NEO4J_USER and NEO4J_PASSWORD.",
        )
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable during readiness check: %s", type(exc).__name__)
        return ServiceCheck(
            status="unavailable",
            detail="Neo4j service is unreachable.",
        )


async def check_ollama(settings: Settings) -> ServiceCheck:
    """Verify Ollama HTTP API reachability and check required local models."""
    started = time.perf_counter()
    tags_url = f"{settings.ollama_base_url}/api/tags"

    async def _probe() -> httpx.Response:
        async with httpx.AsyncClient(timeout=settings.ollama_timeout_seconds) as client:
            response = await client.get(tags_url)
            response.raise_for_status()
            return response

    try:
        response = await retry_with_backoff(
            _probe,
            max_retries=settings.ollama_max_retries,
            retryable_exceptions=(OSError, TimeoutError, httpx.RequestError),
        )
        payload = response.json()
        installed_names = {
            str(item.get("name", ""))
            for item in payload.get("models", [])
            if isinstance(item, dict) and item.get("name")
        }
        models_present = {
            settings.ollama_llm_model: _model_is_available(
                settings.ollama_llm_model, installed_names
            ),
            settings.ollama_embed_model: _model_is_available(
                settings.ollama_embed_model, installed_names
            ),
        }
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        missing = [name for name, ok in models_present.items() if not ok]
        if missing:
            return ServiceCheck(
                status="unavailable",
                latency_ms=latency_ms,
                detail=f"Ollama is reachable, but required models are missing: {', '.join(missing)}.",
                models_present=models_present,
            )
        return ServiceCheck(
            status="ok",
            latency_ms=latency_ms,
            detail="Ollama is reachable and required models are available.",
            models_present=models_present,
        )
    except httpx.HTTPStatusError as exc:
        logger.warning("Ollama returned HTTP %s on /api/tags.", exc.response.status_code)
        return ServiceCheck(
            status="unavailable",
            detail=f"Ollama returned unexpected HTTP {exc.response.status_code}.",
        )
    except (httpx.RequestError, OSError, TimeoutError, ValueError) as exc:
        logger.warning("Ollama unavailable during readiness check: %s", type(exc).__name__)
        return ServiceCheck(
            status="unavailable",
            detail="Ollama service is unreachable.",
        )
