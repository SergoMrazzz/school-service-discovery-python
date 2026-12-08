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

    settings = Settings(_env_file=None)

    assert settings.service_name == "grade-service"
    assert settings.service_port == 8123
    assert str(settings.consul_url) == "http://consul.local:8500/"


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
    ],
)
def test_invalid_configuration_is_rejected(
    overrides: dict[str, object], field: str
) -> None:
    with pytest.raises(ValidationError, match=field):
        Settings(_env_file=None, **overrides)
