"""Structured JSON logging with per-request correlation IDs.

Structured logs make debugging easier and let us trace a single HTTP request
across functions using `request_id` without logging secrets or student data.
"""

from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import sys

# Stores the active request ID for the current async task.
request_id_ctx: ContextVar[str] = ContextVar("request_id", default="-")


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "request_id": request_id_ctx.get(),
            "message": record.getMessage(),
        }
        # Attach optional structured context if provided via `extra={"context": ...}`.
        extra_context = getattr(record, "context", None)
        if isinstance(extra_context, dict):
            payload["context"] = extra_context
        if record.exc_info:
            # Keep traceback inside server logs only (never sent to HTTP clients).
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Configure root logger to emit structured JSON to stdout."""
    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter())

    # Replace existing handlers to avoid duplicate log lines on reload.
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
