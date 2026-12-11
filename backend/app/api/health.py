"""Liveness and readiness API endpoints."""

import asyncio
from typing import Literal

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel

from app.core.config import Settings, get_settings
from app.services.health import ReadinessResponse, check_neo4j, check_ollama

router = APIRouter(prefix="/health", tags=["Health"])


class LivenessResponse(BaseModel):
    """Response schema for GET /health/live."""

    status: Literal["ok"]
    service: str
    environment: str


@router.get(
    "/live",
    response_model=LivenessResponse,
    summary="Liveness probe",
    description="Returns 200 OK if the FastAPI process is running.",
)
async def health_live(settings: Settings = Depends(get_settings)) -> LivenessResponse:
    """Confirm the web server process is alive."""
    return LivenessResponse(
        status="ok",
        service=settings.app_name,
        environment=settings.app_env,
    )


@router.get(
    "/ready",
    response_model=ReadinessResponse,
    summary="Readiness probe",
    description="Verifies that Neo4j and Ollama (with configured models) are reachable.",
)
async def health_ready(
    response: Response,
    settings: Settings = Depends(get_settings),
) -> ReadinessResponse:
    """Verify downstream services are ready; return 503 if any dependency is down."""
    neo4j_result, ollama_result = await asyncio.gather(
        check_neo4j(settings),
        check_ollama(settings),
    )

    all_ready = neo4j_result.status == "ok" and ollama_result.status == "ok"
    if not all_ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return ReadinessResponse(
        status="ready" if all_ready else "unavailable",
        services={
            "neo4j": neo4j_result,
            "ollama": ollama_result,
        },
    )
