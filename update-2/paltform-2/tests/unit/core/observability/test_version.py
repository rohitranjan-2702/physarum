"""Unit tests for core/observability/version.py."""
from agentic_platform.core.observability.version import UNKNOWN, get_version_info


def test_defaults_to_unknown(monkeypatch):
    monkeypatch.delenv("APP_VERSION", raising=False)
    monkeypatch.delenv("GIT_SHA", raising=False)
    assert get_version_info() == {"app_version": UNKNOWN, "git_sha": UNKNOWN}


def test_reads_environment(monkeypatch):
    monkeypatch.setenv("APP_VERSION", "1.4.2")
    monkeypatch.setenv("GIT_SHA", "d94cc2f")
    assert get_version_info() == {"app_version": "1.4.2", "git_sha": "d94cc2f"}


def test_empty_values_are_unknown(monkeypatch):
    monkeypatch.setenv("APP_VERSION", "")
    monkeypatch.setenv("GIT_SHA", "")
    assert get_version_info()["git_sha"] == UNKNOWN


def test_not_cached_between_calls(monkeypatch):
    monkeypatch.setenv("GIT_SHA", "aaaa111")
    assert get_version_info()["git_sha"] == "aaaa111"
    monkeypatch.setenv("GIT_SHA", "bbbb222")
    assert get_version_info()["git_sha"] == "bbbb222"
