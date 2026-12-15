from __future__ import annotations

import ipaddress
import re
from functools import lru_cache

from pydantic import AnyHttpUrl, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="APP_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    service_name: str = Field(default="student-service", min_length=1)
    service_host: str = "127.0.0.1"
    service_port: int = Field(default=0, ge=0, le=65535)
    consul_url: AnyHttpUrl = "http://127.0.0.1:8500"
    consul_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    discovery_cache_ttl_seconds: float = Field(
        default=2.0, ge=0, le=300, allow_inf_nan=False
    )
    http_connect_timeout_seconds: float = Field(default=2.0, gt=0, le=60)
    http_read_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    http_pool_timeout_seconds: float = Field(default=2.0, gt=0, le=60)
    gateway_rate_limit_requests: int = Field(default=30, gt=0, le=100000)
    gateway_rate_limit_window_seconds: float = Field(
        default=60.0, gt=0, le=3600, allow_inf_nan=False
    )
    enable_dev_metrics: bool = False
    health_check_interval: str = "10s"
    health_check_timeout: str = "5s"
    health_check_deregister_after: str = "5m"

    @field_validator("service_name")
    @classmethod
    def service_name_is_not_blank(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("service_name must not be blank")
        if re.fullmatch(r"[a-z][a-z0-9-]*", normalized) is None:
            raise ValueError(
                "service_name must start with a lowercase letter and contain "
                "only lowercase letters, digits, or hyphens"
            )
        return normalized

    @field_validator("service_host")
    @classmethod
    def service_host_is_an_ip_address(cls, value: str) -> str:
        try:
            return str(ipaddress.ip_address(value))
        except ValueError as exc:
            raise ValueError("service_host must be an IPv4 or IPv6 address") from exc

    @model_validator(mode="after")
    def dev_metrics_require_loopback(self) -> Settings:
        if self.enable_dev_metrics and not ipaddress.ip_address(
            self.service_host
        ).is_loopback:
            raise ValueError("development metrics require a loopback service_host")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
