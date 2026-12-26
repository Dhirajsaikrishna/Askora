"""FastAPI application entry point for Askora (Local Graph RAG University Policy Assistant)."""

from contextlib import asynccontextmanager
import logging
import re
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.api.admin_auth import router as admin_auth_router
from app.api.admin_docs import router as admin_docs_router
from app.api.admin_governance import router as admin_governance_router
from app.api.admin_graph import router as admin_graph_router
from app.api.health import router as health_router
from app.api.qa import router as qa_router
from app.core.config import Settings, get_settings
from app.core.errors import ErrorResponse, register_exception_handlers
from app.core.logging import configure_logging, request_id_ctx

logger = logging.getLogger(__name__)

# Allow only safe characters if a caller supplies X-Request-ID.
_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Log startup and shutdown events cleanly."""
    settings = get_settings()
    logger.info(
        "Starting FastAPI application",
        extra={"context": {"app_env": settings.app_env, "app_port": settings.app_port}},
    )
    yield
    logger.info("Shutting down FastAPI application")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build and configure the FastAPI application instance."""
    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.log_level)

    app = FastAPI(
        title=resolved_settings.app_name,
        version="0.1.0",
        description="Local Graph RAG API for university student FAQs.",
        lifespan=lifespan,
        responses={
            422: {"model": ErrorResponse},
            500: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
    )

    # Restrictive CORS: allow only explicitly configured frontend origins.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID", "X-CSRF-Token"],
    )

    @app.middleware("http")
    async def request_context_and_security_headers(request: Request, call_next):
        """Attach request correlation ID, security headers, and safe access logging."""
        incoming_id = request.headers.get("X-Request-ID", "").strip()
        request_id = (
            incoming_id if _SAFE_REQUEST_ID_RE.match(incoming_id) else str(uuid.uuid4())
        )
        token = request_id_ctx.set(request_id)
        started = time.perf_counter()

        try:
            response = await call_next(request)
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            response.headers["X-Request-ID"] = request_id
            # Baseline security headers on every response.
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
            response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
            if request.url.path.startswith("/api/v1/admin"):
                response.headers["Cache-Control"] = "no-store"

            logger.info(
                "HTTP request completed",
                extra={
                    "context": {
                        "method": request.method,
                        "path": request.url.path,
                        "status_code": response.status_code,
                        "duration_ms": duration_ms,
                    }
                },
            )
            return response
        finally:
            request_id_ctx.reset(token)

    register_exception_handlers(app)
    app.include_router(health_router)
    app.include_router(admin_auth_router)
    app.include_router(admin_docs_router)
    app.include_router(admin_governance_router)
    app.include_router(admin_graph_router)
    app.include_router(qa_router)
    return app


app = create_app()
