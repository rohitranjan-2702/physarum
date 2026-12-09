"""Unit tests for core/observability/provider/*.py (PLAN.md, phase 2).

Fixes the interface mismatch: the facade calls setup_tracing/metrics/logging, which
the base class never declared and the OTel provider only had as private methods.
"""
import inspect
from unittest.mock import patch

import pytest

from agentic_platform.core.observability.provider import otel_provider as op
from agentic_platform.core.observability.provider.base_observability_provider import BaseObservabilityProvider

SETUP_METHODS = ("setup_tracing", "setup_metrics", "setup_logging")


class TestBaseContract:
    @pytest.mark.parametrize("name", SETUP_METHODS)
    def test_setup_methods_are_abstract(self, name):
        assert name in BaseObservabilityProvider.__abstractmethods__

    def test_incomplete_subclass_cannot_be_instantiated(self):
        class Partial(BaseObservabilityProvider):
            def get_tracer(self, name): ...
            def get_meter(self, name): ...
            def get_logger(self, name): ...

        with pytest.raises(TypeError):
            Partial()


@pytest.fixture
def provider():
    """An OTel provider with network exporters and global registration stubbed out."""
    with patch.object(op, "OTLPSpanExporter"), patch.object(op, "OTLPMetricExporter"), \
         patch.object(op, "BatchSpanProcessor"), patch.object(op, "PeriodicExportingMetricReader"), \
         patch.object(op.trace, "set_tracer_provider") as set_tracer, \
         patch.object(op.metrics, "set_meter_provider") as set_meter:
        instance = op.OpenTelemetryProvider(service_name="svc", service_version="1.2.3")
        instance._set_tracer, instance._set_meter = set_tracer, set_meter
        yield instance


class TestOpenTelemetryProvider:
    def test_is_a_base_provider(self, provider):
        assert isinstance(provider, BaseObservabilityProvider)

    @pytest.mark.parametrize("name", SETUP_METHODS)
    def test_public_setup_methods_exist(self, provider, name):
        assert callable(getattr(provider, name))
        assert not inspect.isabstract(type(provider))

    def test_construction_does_not_register_global_providers(self, provider):
        provider._set_tracer.assert_not_called()
        provider._set_meter.assert_not_called()

    def test_setup_tracing_registers_tracer_provider(self, provider):
        provider.setup_tracing()
        provider._set_tracer.assert_called_once()

    def test_setup_metrics_registers_meter_provider(self, provider):
        provider.setup_metrics()
        provider._set_meter.assert_called_once()

    def test_setup_tracing_is_idempotent(self, provider):
        provider.setup_tracing()
        provider.setup_tracing()
        provider._set_tracer.assert_called_once()

    def test_resource_carries_service_identity(self, provider):
        attrs = provider.resource.attributes
        assert attrs["service.name"] == "svc"
        assert attrs["service.version"] == "1.2.3"

    def test_endpoint_from_environment(self, monkeypatch):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4317")
        assert op.OpenTelemetryProvider("svc").otlp_endpoint == "http://collector:4317"

    def test_get_logger_does_not_duplicate_handlers(self, provider):
        provider.setup_logging()
        first = list(provider.get_logger("dup-check").handlers)
        second = list(provider.get_logger("dup-check").handlers)
        assert first == second
