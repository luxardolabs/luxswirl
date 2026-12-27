"""The package. Before anything else of it is imported, the OTEL_ settings are made safe:
OpenTelemetry reads some as it is imported."""

from app.shared.otel_settings import settle

settle()
