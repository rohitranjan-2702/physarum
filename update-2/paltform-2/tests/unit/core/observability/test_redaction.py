"""Unit tests for core/observability/redaction.py (hash-only in prod)."""
import logging

import pytest

from agentic_platform.core.observability.redaction import (
    ContentMode,
    ContentPolicy,
    resolve_content_mode,
)

SECRET = "my password is hunter2"


class TestResolveContentMode:
    def test_default_is_hash(self, monkeypatch):
        monkeypatch.delenv("AUDIT_CONTENT_MODE", raising=False)
        monkeypatch.setenv("ENVIRONMENT", "local")
        assert resolve_content_mode() is ContentMode.HASH

    @pytest.mark.parametrize("env", ["local", "dev", "development", "test", "LOCAL"])
    def test_full_allowed_in_non_prod(self, monkeypatch, env):
        monkeypatch.setenv("AUDIT_CONTENT_MODE", "full")
        monkeypatch.setenv("ENVIRONMENT", env)
        assert resolve_content_mode() is ContentMode.FULL

    @pytest.mark.parametrize("env", ["prod", "production", "staging", "agentcore", "something-else"])
    def test_full_downgraded_outside_non_prod(self, monkeypatch, env):
        monkeypatch.setenv("AUDIT_CONTENT_MODE", "full")
        monkeypatch.setenv("ENVIRONMENT", env)
        assert resolve_content_mode() is ContentMode.HASH

    def test_unset_environment_fails_closed(self, monkeypatch):
        monkeypatch.setenv("AUDIT_CONTENT_MODE", "full")
        monkeypatch.delenv("ENVIRONMENT", raising=False)
        assert resolve_content_mode() is ContentMode.HASH

    def test_garbage_mode_is_hash(self, monkeypatch):
        monkeypatch.setenv("AUDIT_CONTENT_MODE", "everything")
        monkeypatch.setenv("ENVIRONMENT", "local")
        assert resolve_content_mode() is ContentMode.HASH

    def test_downgrade_is_logged(self, monkeypatch, caplog):
        monkeypatch.setenv("AUDIT_CONTENT_MODE", "full")
        monkeypatch.setenv("ENVIRONMENT", "prod")
        with caplog.at_level(logging.WARNING):
            resolve_content_mode()
        assert any(getattr(r, "event", None) == "audit_content_mode_downgraded" for r in caplog.records)


class TestHashMode:
    def test_render_has_hash_and_length_but_no_text(self):
        out = ContentPolicy(mode=ContentMode.HASH, salt="").render(SECRET)
        assert out["len"] == len(SECRET)
        assert len(out["hash"]) == 64
        assert out["alg"] == "sha256"
        assert "text" not in out
        assert SECRET not in str(out)

    def test_none_renders_none(self):
        assert ContentPolicy(mode=ContentMode.HASH).render(None) is None

    def test_empty_string_is_rendered(self):
        out = ContentPolicy(mode=ContentMode.HASH, salt="").render("")
        assert out["len"] == 0 and out["hash"]

    def test_same_input_same_hash(self):
        policy = ContentPolicy(mode=ContentMode.HASH, salt="s")
        assert policy.digest(SECRET) == policy.digest(SECRET)

    def test_different_input_different_hash(self):
        policy = ContentPolicy(mode=ContentMode.HASH, salt="s")
        assert policy.digest("a") != policy.digest("b")

    def test_salt_changes_hash_and_alg(self):
        plain = ContentPolicy(mode=ContentMode.HASH, salt="")
        salted = ContentPolicy(mode=ContentMode.HASH, salt="secret")
        assert plain.digest(SECRET) != salted.digest(SECRET)
        assert salted.render(SECRET)["alg"] == "hmac-sha256"

    def test_salt_read_from_environment(self, monkeypatch):
        monkeypatch.setenv("AUDIT_HASH_SALT", "from-env")
        assert ContentPolicy(mode=ContentMode.HASH).render("x")["alg"] == "hmac-sha256"

    def test_structured_values_hash_canonically(self):
        policy = ContentPolicy(mode=ContentMode.HASH, salt="s")
        assert policy.digest({"a": 1, "b": 2}) == policy.digest({"b": 2, "a": 1})

    def test_hash_matches_between_str_and_equivalent_text(self):
        policy = ContentPolicy(mode=ContentMode.HASH, salt="s")
        assert policy.render("abc")["hash"] == policy.digest("abc")


class TestFullMode:
    def test_includes_text(self):
        out = ContentPolicy(mode=ContentMode.FULL, salt="").render(SECRET)
        assert out["text"] == SECRET
        assert out["truncated"] is False
        assert out["hash"]

    def test_truncates(self):
        out = ContentPolicy(mode=ContentMode.FULL, max_chars=5, salt="").render("abcdefghij")
        assert out["text"] == "abcde"
        assert out["truncated"] is True
        assert out["len"] == 10

    def test_hash_covers_full_text_not_truncated_text(self):
        policy = ContentPolicy(mode=ContentMode.FULL, max_chars=3, salt="")
        assert policy.render("abcdef")["hash"] == policy.digest("abcdef")

    def test_invalid_max_chars_env_falls_back(self, monkeypatch):
        monkeypatch.setenv("AUDIT_MAX_CONTENT_CHARS", "lots")
        policy = ContentPolicy(mode=ContentMode.FULL)
        assert policy.max_chars == 8192

    def test_negative_max_chars_clamped(self):
        assert ContentPolicy(mode=ContentMode.FULL, max_chars=-5).max_chars == 0
