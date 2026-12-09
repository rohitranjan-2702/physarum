import pytest

from agentic_platform.core.context.request_context import auth_context_var
from agentic_platform.core.models.auth_models import AgenticPlatformAuth, UserAuth, ServiceAuth

CALLER_USER_ID = "caller-user"
OTHER_USER_ID = "other-user"

USER_CLIENT_ID = "user-client"
M2M_CLIENT_ID = "m2m-client"


@pytest.fixture
def set_auth():
    """Set the request auth context for a test and restore it afterwards."""
    tokens = []

    def _set(auth):
        tokens.append(auth_context_var.set(auth))

    yield _set

    for token in reversed(tokens):
        auth_context_var.reset(token)


@pytest.fixture
def caller_auth(set_auth):
    """Authenticate the test as CALLER_USER_ID."""
    set_auth(AgenticPlatformAuth.from_user(UserAuth(user_id=CALLER_USER_ID)))
    return CALLER_USER_ID


@pytest.fixture
def other_user_id():
    """A user_id belonging to someone other than the caller."""
    return OTHER_USER_ID


@pytest.fixture
def service_auth(set_auth):
    """Authenticate the test as an M2M service (no user identity)."""
    set_auth(AgenticPlatformAuth.from_service(ServiceAuth(service_id="svc", name="svc")))


@pytest.fixture
def cognito_env(monkeypatch):
    """Non-local environment with Cognito configuration, as in a real deployment."""
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("COGNITO_USER_POOL_ID", "pool")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("COGNITO_USER_CLIENT_ID", USER_CLIENT_ID)
    monkeypatch.setenv("COGNITO_M2M_CLIENT_ID", M2M_CLIENT_ID)
    # The converter reads these at import time, so patch the module constants too.
    import agentic_platform.core.middleware.auth.token_auth_converter as converter
    monkeypatch.setattr(converter, "USER_CLIENT_ID", USER_CLIENT_ID)
    monkeypatch.setattr(converter, "M2M_CLIENT_ID", M2M_CLIENT_ID)


@pytest.fixture
def fake_tokens(monkeypatch, cognito_env):
    """Make CognitoTokenVerifier accept a fixed set of fake tokens (no JWKS network call)."""
    from fastapi import HTTPException
    from agentic_platform.core.middleware.auth.token_verifier import CognitoTokenVerifier

    payloads = {
        "user-token": {"sub": CALLER_USER_ID, "client_id": USER_CLIENT_ID, "username": "caller"},
        "other-user-token": {"sub": OTHER_USER_ID, "client_id": USER_CLIENT_ID, "username": "other"},
        "service-token": {"client_id": M2M_CLIENT_ID, "name": "svc"},
        "unknown-client-token": {"sub": "x", "client_id": "someone-else"},
        "no-client-token": {"sub": "x"},
    }

    def validate(self, token):
        if token not in payloads:
            raise HTTPException(status_code=401, detail="Invalid authentication token")
        return payloads[token]

    monkeypatch.setattr(CognitoTokenVerifier, "validate_token", validate)
    return payloads
