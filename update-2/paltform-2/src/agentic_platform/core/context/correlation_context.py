"""Per-request correlation identifiers shared by logs, audit records and spans.

The contextvar holds a *mutable* ``CorrelationState``. Starlette runs endpoints in
tasks created after the outermost middleware has set the contextvar, so the task
shares the same state object. That lets an endpoint call ``bind_session`` and have
the outer ``RequestIdMiddleware`` see the session id when it logs the finish line.
"""
import contextvars
from contextvars import Token
from dataclasses import dataclass
from typing import Optional


@dataclass
class CorrelationState:
    request_id: str
    session_id: Optional[str] = None
    agent_id: Optional[str] = None


_state_var: contextvars.ContextVar[Optional[CorrelationState]] = contextvars.ContextVar(
    "correlation_state", default=None
)


def start_correlation(request_id: str) -> Token:
    """Begin a request scope. Returns a token for ``reset_correlation``."""
    return _state_var.set(CorrelationState(request_id=request_id))


def reset_correlation(token: Token) -> None:
    """End a request scope."""
    _state_var.reset(token)


def get_correlation() -> Optional[CorrelationState]:
    return _state_var.get()


def get_request_id() -> Optional[str]:
    state = _state_var.get()
    return state.request_id if state else None


def get_session_id() -> Optional[str]:
    state = _state_var.get()
    return state.session_id if state else None


def get_agent_id() -> Optional[str]:
    state = _state_var.get()
    return state.agent_id if state else None


def bind_session(session_id: Optional[str], agent_id: Optional[str] = None) -> None:
    """Attach the session (and optionally agent) to the current request.

    No-op outside a request scope, so unit tests and scripts can call it freely.
    """
    state = _state_var.get()
    if state is None:
        return
    if session_id:
        state.session_id = session_id
    if agent_id:
        state.agent_id = agent_id


def get_user_id() -> Optional[str]:
    """user_id of the authenticated caller, or None (service callers, no auth)."""
    from agentic_platform.core.context.request_context import get_auth_context

    auth = get_auth_context()
    if auth is None or getattr(auth, "type", None) != "user":
        return None
    user = getattr(auth, "user", None)
    return getattr(user, "user_id", None) if user is not None else None
