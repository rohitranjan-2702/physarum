"""User-only auth middleware for the billing MCP server.

Wraps the platform ``AuthMiddleware`` and tightens it for this server:
  * only end-user tokens are accepted (service/M2M tokens are rejected),
  * auth failures are returned as real 401/403 responses (an HTTPException raised
    inside BaseHTTPMiddleware would otherwise surface as a 500),
  * an unrecognised token (converter returns None) is a 401, not a crash,
  * excluded paths are matched exactly, not by prefix.
"""

import logging
import os
from typing import Awaitable, Callable, List, Optional

from fastapi import HTTPException, Request, Response
from starlette.responses import JSONResponse
from starlette.status import HTTP_401_UNAUTHORIZED, HTTP_403_FORBIDDEN
from starlette.types import ASGIApp

from agentic_platform.core.middleware.auth.auth_middleware import AuthMiddleware
from agentic_platform.core.models.auth_models import AgenticPlatformAuth

logger = logging.getLogger(__name__)

# Env vars the Cognito verifier/converter read at import time. If they are unset, a
# validly signed token with no client_id would satisfy `None == None` in the converter
# and be classified as a service, so refuse to start instead.
REQUIRED_AUTH_ENV = (
    "COGNITO_USER_POOL_ID",
    "AWS_DEFAULT_REGION",
    "COGNITO_USER_CLIENT_ID",
    "COGNITO_M2M_CLIENT_ID",
)


def validate_auth_config() -> None:
    """Fail startup if Cognito configuration is missing (skipped in local mode)."""
    if os.getenv("ENVIRONMENT", "").lower() == "local":
        return
    missing = [name for name in REQUIRED_AUTH_ENV if not os.getenv(name)]
    if missing:
        raise ValueError(f"Missing required auth configuration: {', '.join(missing)}")


class UserOnlyAuthMiddleware(AuthMiddleware):
    """AuthMiddleware that only admits verified end users and returns proper status codes."""

    def __init__(self, app: ASGIApp, excluded_paths: Optional[List[str]] = None):
        super().__init__(app, excluded_paths=excluded_paths or ["/health"])

    def is_path_excluded(self, path: str) -> bool:
        # Exact match only: the base class uses startswith, so "/health-anything" would bypass auth.
        return path in self.excluded_paths

    def authenticate_request(self, request: Request) -> AgenticPlatformAuth:
        auth_result = super().authenticate_request(request)
        if auth_result is None:
            logger.warning("Token did not map to a known client")
            raise HTTPException(status_code=HTTP_401_UNAUTHORIZED, detail="Invalid authentication token")
        if auth_result.type != "user" or auth_result.user is None or not auth_result.user.user_id:
            logger.warning("Rejected non-user token for billing access")
            raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail="A user token is required")
        return auth_result

    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        try:
            return await super().dispatch(request, call_next)
        except HTTPException as e:
            return JSONResponse({"detail": e.detail}, status_code=e.status_code)
