"""Pure-ASGI middleware that assigns every HTTP request a correlation ID.

It is deliberately not a ``BaseHTTPMiddleware``: that class buffers/wraps streaming
bodies and runs the endpoint in a separate task, which is a poor fit for the SSE
``/stream`` endpoints. Add it LAST in ``configuration_server_middleware`` so it is
the outermost layer and even 401s and CORS preflights carry an ID.
"""
import logging
import re
import time
import uuid
from typing import Iterable, Optional

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agentic_platform.core.context.correlation_context import (
    get_correlation,
    reset_correlation,
    start_correlation,
)

logger = logging.getLogger(__name__)

DEFAULT_HEADER = "X-Request-ID"
DEFAULT_QUIET_PATHS = ("/health", "/ping", "/metrics")
# Only accept IDs that are safe to put in logs and headers.
_VALID_ID = re.compile(r"^[A-Za-z0-9._\-]{8,128}$")


def _resolve_request_id(scope: Scope, header_name: str) -> str:
    wanted = header_name.lower().encode("latin-1")
    for name, value in scope.get("headers", []):
        if name == wanted:
            candidate = value.decode("latin-1")
            if _VALID_ID.match(candidate):
                return candidate
            break
    return str(uuid.uuid4())


class RequestIdMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        header_name: str = DEFAULT_HEADER,
        quiet_paths: Iterable[str] = DEFAULT_QUIET_PATHS,
    ):
        self.app = app
        self.header_name = header_name
        self.quiet_paths = tuple(quiet_paths)

    def _is_quiet(self, path: str) -> bool:
        return any(path == p or path.startswith(p + "/") for p in self.quiet_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _resolve_request_id(scope, self.header_name)
        scope.setdefault("state", {})["request_id"] = request_id
        token = start_correlation(request_id)

        method = scope.get("method", "")
        path = scope.get("path", "")  # original path: PathTransformMiddleware runs inside us
        quiet = self._is_quiet(path)
        started = time.monotonic()
        status_code: Optional[int] = None

        async def send_with_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                MutableHeaders(scope=message).append(self.header_name, request_id)
            await send(message)

        if not quiet:
            logger.info(
                "request_started",
                extra={"event": "request_started", "method": method, "path": path},
            )
        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            logger.exception(
                "request_failed",
                extra={"event": "request_failed", "method": method, "path": path},
            )
            if status_code is not None:
                # Response already started (e.g. mid-stream): too late to send a 500.
                raise
            # Starlette's ServerErrorMiddleware sits OUTSIDE us, so its 500 would not
            # carry the request id. Answer here instead so the caller can quote it.
            await send_with_id(
                {"type": "http.response.start", "status": 500, "headers": [(b"content-type", b"text/plain; charset=utf-8")]}
            )
            await send_with_id({"type": "http.response.body", "body": b"Internal Server Error"})
        finally:
            if not quiet:
                # AuthMiddleware stores its result in scope["state"], which we share.
                auth = scope.get("state", {}).get("auth")
                user = getattr(auth, "user", None) if getattr(auth, "type", None) == "user" else None
                state = get_correlation()
                logger.info(
                    "request_finished",
                    extra={
                        "event": "request_finished",
                        "method": method,
                        "path": path,
                        "status_code": status_code,
                        "duration_ms": round((time.monotonic() - started) * 1000, 2),
                        "user_id": getattr(user, "user_id", None),
                        "session_id": state.session_id if state else None,
                    },
                )
            reset_correlation(token)
