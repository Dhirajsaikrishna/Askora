"""Tests for Milestone 0 FastAPI skeleton, health probes, retries, and security headers."""

import asyncio
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import httpx
import pytest

from app.core.config import Settings, get_settings
from app.main import create_app
from app.services.health import ServiceCheck, check_ollama, retry_with_backoff


def _test_settings() -> Settings:
    """Create isolated test settings without reading any local .env file."""
    return Settings(
        _env_file=None,
        neo4j_password="test-only-local-password",
        neo4j_max_retries=0,
        ollama_max_retries=0,
    )


def test_health_live_and_security_headers() -> None:
    """GET /health/live should return 200 OK with security headers and X-Request-ID."""
    settings = _test_settings()
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings

    client = TestClient(app)
    response = client.get("/health/live", headers={"X-Request-ID": "req-m0-check"})

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "University Student FAQ System",
        "environment": "development",
    }
    assert response.headers["X-Request-ID"] == "req-m0-check"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"


def test_health_ready_returns_200_when_services_ok() -> None:
    """GET /health/ready should return 200 when both Neo4j and Ollama report ok."""
    settings = _test_settings()
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings

    ok_neo4j = ServiceCheck(status="ok", latency_ms=4.2, detail="Neo4j Bolt connection verified.")
    ok_ollama = ServiceCheck(
        status="ok",
        latency_ms=6.1,
        detail="Ollama is reachable and required models are available.",
        models_present={"qwen2.5:3b": True, "nomic-embed-text": True},
    )

    with (
        patch("app.api.health.check_neo4j", new=AsyncMock(return_value=ok_neo4j)),
        patch("app.api.health.check_ollama", new=AsyncMock(return_value=ok_ollama)),
    ):
        client = TestClient(app)
        response = client.get("/health/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["services"]["neo4j"]["status"] == "ok"
    assert body["services"]["ollama"]["status"] == "ok"


def test_health_ready_returns_503_when_dependency_unavailable() -> None:
    """GET /health/ready should return 503 Service Unavailable if Neo4j or Ollama is down."""
    settings = _test_settings()
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings

    down_neo4j = ServiceCheck(status="unavailable", detail="Neo4j service is unreachable.")
    ok_ollama = ServiceCheck(status="ok", latency_ms=5.0, detail="Ok")

    with (
        patch("app.api.health.check_neo4j", new=AsyncMock(return_value=down_neo4j)),
        patch("app.api.health.check_ollama", new=AsyncMock(return_value=ok_ollama)),
    ):
        client = TestClient(app)
        response = client.get("/health/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "unavailable"
    assert body["services"]["neo4j"]["status"] == "unavailable"


def test_consistent_error_envelope_on_404() -> None:
    """Unknown routes should return the standard ErrorResponse JSON without tracebacks."""
    settings = _test_settings()
    app = create_app(settings=settings)
    client = TestClient(app)

    response = client.get("/does-not-exist")
    assert response.status_code == 404
    body = response.json()
    assert "error" in body
    assert body["error"]["code"] == "HTTP_404"
    assert "request_id" in body["error"]
    assert "Traceback" not in response.text


def test_check_ollama_detects_missing_and_latest_models() -> None:
    """check_ollama should normalize `:latest` tags and flag missing configured models."""
    settings = _test_settings()

    mock_response = httpx.Response(
        status_code=200,
        json={"models": [{"name": "nomic-embed-text:latest"}]},
        request=httpx.Request("GET", "http://127.0.0.1:11434/api/tags"),
    )

    with patch("httpx.AsyncClient.get", new=AsyncMock(return_value=mock_response)):
        result = asyncio.run(check_ollama(settings))

    assert result.status == "unavailable"
    assert result.models_present == {"qwen2.5:3b": False, "nomic-embed-text": True}
    assert "qwen2.5:3b" in result.detail


def test_retry_with_backoff_retries_and_succeeds() -> None:
    """retry_with_backoff should retry transient errors up to max_retries."""
    attempts = 0

    async def flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise TimeoutError("transient timeout")
        return "ok"

    result = asyncio.run(
        retry_with_backoff(flaky, max_retries=2, base_delay_seconds=0.001)
    )
    assert result == "ok"
    assert attempts == 3


def test_retry_with_backoff_stops_after_max_retries() -> None:
    """retry_with_backoff should raise once max_retries is exhausted."""
    attempts = 0

    async def always_fails() -> str:
        nonlocal attempts
        attempts += 1
        raise OSError("connection refused")

    with pytest.raises(OSError):
        asyncio.run(
            retry_with_backoff(always_fails, max_retries=2, base_delay_seconds=0.001)
        )
    assert attempts == 3
