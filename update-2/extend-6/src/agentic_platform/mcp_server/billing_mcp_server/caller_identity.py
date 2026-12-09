"""Resolve the authenticated caller for the billing MCP server."""

from agentic_platform.core.context.request_context import get_auth_context
from agentic_platform.core.models.auth_models import AgenticPlatformAuth


class AuthenticationRequired(Exception):
    """Raised when a tool is invoked without a verified end-user identity."""


def get_caller_user_id() -> str:
    """
    Return the user_id of the authenticated caller from the request context.

    Billing operations must be scoped to the verified caller, never to an id
    supplied by the model. Fails closed if there is no authenticated *user*
    on the request (service/M2M tokens do not qualify).
    """
    auth: AgenticPlatformAuth | None = get_auth_context()
    if auth is None or auth.type != "user" or auth.user is None or not auth.user.user_id:
        raise AuthenticationRequired("An authenticated user is required to read invoices")
    return auth.user.user_id
