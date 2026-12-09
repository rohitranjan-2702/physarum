import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from agentic_platform.core.context.request_context import get_auth_context
from agentic_platform.mcp_server.billing_mcp_server.auth_middleware import (
    UserOnlyAuthMiddleware,
    validate_auth_config,
)


async def whoami(request):
    auth = get_auth_context()
    return JSONResponse({"user_id": auth.user.user_id if auth and auth.user else None})


async def ok(request):
    return JSONResponse({"ok": True})


def make_client():
    from agentic_platform.core.middleware.request_context_middleware import RequestContextMiddleware

    app = Starlette(routes=[
        Route("/whoami", whoami),
        Route("/health", ok),
        Route("/health-extra", ok),
    ])
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(UserOnlyAuthMiddleware, excluded_paths=["/health"])
    return TestClient(app)


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.usefixtures("fake_tokens")
class TestUserOnlyAuthMiddleware:
    def test_valid_user_token_reaches_handler_with_identity(self):
        response = make_client().get("/whoami", headers=bearer("user-token"))
        assert response.status_code == 200
        assert response.json() == {"user_id": "caller-user"}

    def test_each_request_gets_its_own_identity(self):
        client = make_client()
        assert client.get("/whoami", headers=bearer("user-token")).json()["user_id"] == "caller-user"
        assert client.get("/whoami", headers=bearer("other-user-token")).json()["user_id"] == "other-user"

    def test_missing_token_is_401_not_500(self):
        response = make_client().get("/whoami")
        assert response.status_code == 401

    def test_malformed_header_is_401(self):
        response = make_client().get("/whoami", headers={"Authorization": "Token abc"})
        assert response.status_code == 401

    def test_invalid_token_is_401(self):
        response = make_client().get("/whoami", headers=bearer("garbage"))
        assert response.status_code == 401

    def test_service_token_is_forbidden(self):
        response = make_client().get("/whoami", headers=bearer("service-token"))
        assert response.status_code == 403

    def test_unknown_client_id_is_401_not_crash(self):
        response = make_client().get("/whoami", headers=bearer("unknown-client-token"))
        assert response.status_code == 401

    def test_token_without_client_id_is_not_treated_as_service_or_user(self):
        response = make_client().get("/whoami", headers=bearer("no-client-token"))
        assert response.status_code == 401

    def test_health_is_open(self):
        assert make_client().get("/health").status_code == 200

    def test_health_prefix_does_not_bypass_auth(self):
        assert make_client().get("/health-extra").status_code == 401


class TestValidateAuthConfig:
    def test_missing_cognito_config_fails_startup(self, monkeypatch):
        monkeypatch.setenv("ENVIRONMENT", "test")
        for name in ("COGNITO_USER_POOL_ID", "AWS_DEFAULT_REGION", "COGNITO_USER_CLIENT_ID", "COGNITO_M2M_CLIENT_ID"):
            monkeypatch.delenv(name, raising=False)
        with pytest.raises(ValueError) as exc:
            validate_auth_config()
        assert "COGNITO_USER_CLIENT_ID" in str(exc.value)

    def test_one_missing_value_fails_startup(self, monkeypatch, cognito_env):
        monkeypatch.delenv("COGNITO_M2M_CLIENT_ID")
        with pytest.raises(ValueError):
            validate_auth_config()

    def test_complete_config_passes(self, cognito_env):
        validate_auth_config()

    def test_local_environment_skips_validation(self, monkeypatch):
        monkeypatch.setenv("ENVIRONMENT", "local")
        monkeypatch.delenv("COGNITO_USER_CLIENT_ID", raising=False)
        validate_auth_config()
