import pytest

from agentic_platform.core.models.auth_models import AgenticPlatformAuth, UserAuth
from agentic_platform.mcp_server.billing_mcp_server.caller_identity import (
    AuthenticationRequired,
    get_caller_user_id,
)


class TestGetCallerUserId:
    def test_returns_user_id_from_auth_context(self, caller_auth):
        assert get_caller_user_id() == caller_auth

    def test_no_auth_context_is_rejected(self):
        with pytest.raises(AuthenticationRequired):
            get_caller_user_id()

    def test_service_auth_is_rejected(self, service_auth):
        with pytest.raises(AuthenticationRequired):
            get_caller_user_id()

    def test_user_type_without_user_is_rejected(self, set_auth):
        set_auth(AgenticPlatformAuth(type="user", user=None))
        with pytest.raises(AuthenticationRequired):
            get_caller_user_id()

    def test_empty_user_id_is_rejected(self, set_auth):
        set_auth(AgenticPlatformAuth.from_user(UserAuth(user_id="")))
        with pytest.raises(AuthenticationRequired):
            get_caller_user_id()
