"""Unit tests for core/observability/observability_facade.py (PLAN.md, phase 2)."""
import pytest

from agentic_platform.core.observability import observability_facade as facade_module
from tests.unit.core.observability.fake_provider import FakeProvider


@pytest.fixture(autouse=True)
def reset_global():
    saved = facade_module._instance
    facade_module._instance = None
    yield
    facade_module._instance = saved


class TestFacade:
    def test_construction_runs_all_three_setups_once(self):
        provider = FakeProvider()
        facade_module.ObservabilityFacade("svc", provider)
        assert sorted(provider.calls) == ["logging", "metrics", "tracing"]

    def test_start_span_records_attributes(self):
        provider = FakeProvider()
        facade = facade_module.ObservabilityFacade("svc", provider)
        with facade.start_span("work", attributes={"request_id": "r1"}):
            pass
        (span,) = provider.exporter.get_finished_spans()
        assert span.name == "work" and span.attributes["request_id"] == "r1"

    def test_counter_created_lazily_and_incremented(self):
        facade = facade_module.ObservabilityFacade("svc", FakeProvider())
        facade.increment_counter("requests_total", attributes={"route": "/x"})
        assert "requests_total" in facade.counter_metrics

    def test_histogram_created_lazily(self):
        facade = facade_module.ObservabilityFacade("svc", FakeProvider())
        facade.record_histogram("latency_ms", 12.0)
        assert "latency_ms" in facade.histogram_metrics

    def test_configure_and_get_facade(self):
        configured = facade_module.configure_facade("svc", FakeProvider())
        assert facade_module.get_facade() is configured


class TestNullFacadeFallback:
    """get_facade() must never return None, so callers need no guard."""

    def test_unconfigured_get_facade_is_usable(self):
        facade = facade_module.get_facade()
        assert facade is not None
        with facade.start_span("noop"):
            pass
        facade.info("message")
        facade.increment_counter("c")
        facade.record_histogram("h", 1.0)

    def test_null_facade_is_replaced_after_configure(self):
        null = facade_module.get_facade()
        configured = facade_module.configure_facade("svc", FakeProvider())
        assert facade_module.get_facade() is configured
        assert configured is not null
