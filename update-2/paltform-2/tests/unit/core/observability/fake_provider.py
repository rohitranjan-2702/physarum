"""Shared test double: an in-memory BaseObservabilityProvider (not a test module)."""
import logging

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from agentic_platform.core.observability.provider.base_observability_provider import BaseObservabilityProvider


class FakeProvider(BaseObservabilityProvider):
    """Records setup calls and captures finished spans in memory."""

    def __init__(self):
        self.calls = []
        self.exporter = InMemorySpanExporter()
        self.tracer_provider = TracerProvider()
        self.tracer_provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.meter_provider = MeterProvider()

    def setup_tracing(self):
        self.calls.append("tracing")

    def setup_metrics(self):
        self.calls.append("metrics")

    def setup_logging(self):
        self.calls.append("logging")

    def get_tracer(self, name):
        return self.tracer_provider.get_tracer(name)

    def get_meter(self, name):
        return self.meter_provider.get_meter(name)

    def get_logger(self, name):
        return logging.getLogger(name)
