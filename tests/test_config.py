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
