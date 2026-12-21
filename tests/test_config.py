from __future__ import annotations

import pytest
from pydantic import ValidationError

from school_discovery.config import Settings


def test_configuration_defaults_to_dynamic_port_and_local_consul() -> None:
    settings = Settings(_env_file=None)

    assert settings.service_port == 0
    assert str(settings.consul_url) == "http://127.0.0.1:8500/"


def test_configuration_reads_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_SERVICE_NAME", "grade-service")
    monkeypatch.setenv("APP_SERVICE_PORT", "8123")
    monkeypatch.setenv("APP_CONSUL_URL", "http://consul.local:8500")
    monkeypatch.setenv("APP_DISCOVERY_CACHE_TTL_SECONDS", "3.5")
    monkeypatch.setenv("APP_HTTP_CONNECT_TIMEOUT_SECONDS", "1.5")
    monkeypatch.setenv("APP_HTTP_READ_TIMEOUT_SECONDS", "4")
    monkeypatch.setenv("APP_HTTP_POOL_TIMEOUT_SECONDS", "0.75")
    monkeypatch.setenv("APP_GATEWAY_RATE_LIMIT_REQUESTS", "45")
    monkeypatch.setenv("APP_GATEWAY_RATE_LIMIT_WINDOW_SECONDS", "90")

    settings = Settings(_env_file=None)

    assert settings.service_name == "grade-service"
    assert settings.service_port == 8123
    assert str(settings.consul_url) == "http://consul.local:8500/"
    assert settings.discovery_cache_ttl_seconds == 3.5
    assert settings.http_connect_timeout_seconds == 1.5
    assert settings.http_read_timeout_seconds == 4
    assert settings.http_pool_timeout_seconds == 0.75
    assert settings.gateway_rate_limit_requests == 45
    assert settings.gateway_rate_limit_window_seconds == 90


def test_resilience_configuration_defaults_and_environment_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    defaults = Settings(_env_file=None)
    assert defaults.circuit_breaker_enabled is True
    assert defaults.circuit_breaker_failure_rate_threshold == 50
    assert defaults.circuit_breaker_sliding_window_size == 10
    assert defaults.circuit_breaker_minimum_calls == 5
    assert defaults.circuit_breaker_open_duration_seconds == 10
    assert defaults.circuit_breaker_half_open_max_calls == 2
    assert defaults.retry_enabled is True
    assert defaults.retry_max_attempts == 3
    assert defaults.retry_initial_delay_seconds == 0.2
    assert defaults.retry_backoff_multiplier == 2
    assert defaults.retry_max_delay_seconds == 2

    monkeypatch.setenv("CIRCUIT_BREAKER_ENABLED", "false")
    monkeypatch.setenv("APP_CIRCUIT_BREAKER_MINIMUM_CALLS", "3")
    monkeypatch.setenv("RETRY_MAX_ATTEMPTS", "4")
    monkeypatch.setenv("APP_RETRY_MAX_DELAY_SECONDS", "1.5")
    configured = Settings(_env_file=None)

    assert configured.circuit_breaker_enabled is False
    assert configured.circuit_breaker_minimum_calls == 3
    assert configured.retry_max_attempts == 4
    assert configured.retry_max_delay_seconds == 1.5


def test_health_check_settings_are_configurable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_HEALTH_CHECK_INTERVAL", "3s")
    monkeypatch.setenv("APP_HEALTH_CHECK_TIMEOUT", "2s")
    monkeypatch.setenv("APP_HEALTH_CHECK_DEREGISTER_AFTER", "5m")

    settings = Settings(_env_file=None)

    assert settings.health_check_interval == "3s"
    assert settings.health_check_timeout == "2s"
    assert settings.health_check_deregister_after == "5m"


def test_tracing_settings_accept_environment_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OTEL_TRACING_ENABLED", "true")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "grade-service")
    monkeypatch.setenv(
        "APP_OTEL_EXPORTER_OTLP_ENDPOINT",
        "http://127.0.0.1:14318",
    )
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_PROBABILITY", "0.5")

    settings = Settings(_env_file=None)

    assert settings.otel_tracing_enabled is True
    assert settings.otel_service_name == "grade-service"
    assert str(settings.otel_exporter_otlp_endpoint) == "http://127.0.0.1:14318/"
    assert settings.otel_traces_sampler_probability == 0.5


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"service_port": -1}, "service_port"),
        ({"service_port": 65536}, "service_port"),
        ({"service_host": "not-an-ip"}, "service_host"),
        ({"service_name": "   "}, "service_name"),
        ({"consul_timeout_seconds": 0}, "consul_timeout_seconds"),
        ({"discovery_cache_ttl_seconds": -1}, "discovery_cache_ttl_seconds"),
        ({"discovery_cache_ttl_seconds": 301}, "discovery_cache_ttl_seconds"),
        ({"http_connect_timeout_seconds": 0}, "http_connect_timeout_seconds"),
        ({"http_read_timeout_seconds": 61}, "http_read_timeout_seconds"),
        ({"http_pool_timeout_seconds": 0}, "http_pool_timeout_seconds"),
        ({"gateway_rate_limit_requests": 0}, "gateway_rate_limit_requests"),
        (
            {"gateway_rate_limit_window_seconds": float("inf")},
            "gateway_rate_limit_window_seconds",
        ),
        (
            {
                "circuit_breaker_sliding_window_size": 2,
                "circuit_breaker_minimum_calls": 3,
            },
            "minimum_calls",
        ),
        (
            {
                "retry_initial_delay_seconds": 2.0,
                "retry_max_delay_seconds": 1.0,
            },
            "initial_delay_seconds",
        ),
        (
            {"circuit_breaker_failure_rate_threshold": 0},
            "CIRCUIT_BREAKER_FAILURE_RATE_THRESHOLD",
        ),
        ({"retry_max_attempts": 0}, "RETRY_MAX_ATTEMPTS"),
        (
            {"otel_traces_sampler_probability": 1.1},
            "OTEL_TRACES_SAMPLER_PROBABILITY",
        ),
    ],
)
def test_invalid_configuration_is_rejected(
    overrides: dict[str, object], field: str
) -> None:
    with pytest.raises(ValidationError, match=field):
        Settings(_env_file=None, **overrides)


def test_development_metrics_reject_non_loopback_bind_address() -> None:
    with pytest.raises(ValidationError, match="loopback"):
        Settings(
            _env_file=None,
            service_host="192.0.2.10",
            enable_dev_metrics=True,
        )
