"""
OpenTelemetry tracing utilities for Haris backend.

Tracing is handled by three layers configured in main.py:
1. agent_framework.observability.enable_instrumentation() — gen_ai.* spans
2. AIAgentsInstrumentor().instrument() — azure-ai-agents SDK spans
3. configure_azure_monitor() or configure_otel_providers() — export pipeline

This module re-exports the shared tracer for any code that needs
to create custom spans beyond what the framework emits automatically.
"""

from opentelemetry import trace

tracer = trace.get_tracer(__name__)
