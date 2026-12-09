"""Structured JSON logging with request correlation IDs.

``configure_logging`` replaces the per-server ``logging.basicConfig`` calls. Every
record gets a UTC timestamp plus ``request_id``, ``session_id``, ``agent_id``,
``user_id`` and (when a span is active) ``trace_id`` / ``span_id``, so existing
``logger.info(...)`` calls become searchable by request without being edited.
"""
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Optional, TextIO, Tuple

from agentic_platform.core.context.correlation_context import (
    get_agent_id,
    get_request_id,
    get_session_id,
    get_user_id,
)
from agentic_platform.core.observability.version import get_version_info

_HANDLER_MARK = "_agentic_json_handler"
_BEARER = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=\-]+")
# Attributes present on every LogRecord; anything else came from ``extra=``.
_RESERVED = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime", "taskName"}
_CONTEXT_FIELDS = ("service", "app_version", "git_sha", "request_id", "session_id", "agent_id", "user_id", "trace_id", "span_id")


def scrub(text: str) -> str:
    """Remove bearer tokens from free text."""
    return _BEARER.sub(r"\1[REDACTED]", text)


def _trace_ids() -> Tuple[Optional[str], Optional[str]]:
    try:
        from opentelemetry import trace
    except ImportError:
        return None, None
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return None, None
    return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")


class ContextFilter(logging.Filter):
    """Stamps correlation fields onto each record. Never drops a record."""

    def __init__(self, service_name: str):
        super().__init__()
        self.service_name = service_name

    def filter(self, record: logging.LogRecord) -> bool:
        version = get_version_info()
        trace_id, span_id = _trace_ids()
        values = {
            "service": self.service_name,
            "app_version": version["app_version"],
            "git_sha": version["git_sha"],
            "request_id": get_request_id(),
            "session_id": get_session_id(),
            "agent_id": get_agent_id(),
            "user_id": get_user_id(),
            "trace_id": trace_id,
            "span_id": span_id,
        }
        for key, value in values.items():
            # An explicit ``extra={"user_id": ...}`` from the caller wins.
            if getattr(record, key, None) is None:
                setattr(record, key, value)
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": scrub(record.getMessage()),
        }
        for key in _CONTEXT_FIELDS:
            payload[key] = getattr(record, key, None)
        for key, value in record.__dict__.items():
            if key in _RESERVED or key.startswith("_") or key in payload:
                continue
            payload[key] = value
        if record.exc_info:
            payload["exception"] = scrub(self.formatException(record.exc_info))
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(
    service_name: str,
    level: Optional[str] = None,
    stream: Optional[TextIO] = None,
) -> logging.Handler:
    """Install one JSON handler on the root logger. Safe to call repeatedly."""
    root = logging.getLogger()
    for existing in list(root.handlers):
        if getattr(existing, _HANDLER_MARK, False):
            root.removeHandler(existing)

    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(ContextFilter(service_name))
    setattr(handler, _HANDLER_MARK, True)
    root.addHandler(handler)

    requested = (level or os.getenv("LOG_LEVEL") or "INFO").upper()
    root.setLevel(requested if requested in logging.getLevelNamesMapping() else "INFO")
    return handler
