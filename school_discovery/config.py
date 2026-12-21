from __future__ import annotations

import ipaddress
import re
from functools import lru_cache

from pydantic import AliasChoices, AnyHttpUrl, Field, field_validator, model_validator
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
    circuit_breaker_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "CIRCUIT_BREAKER_ENABLED", "APP_CIRCUIT_BREAKER_ENABLED"
        ),
    )
    circuit_breaker_failure_rate_threshold: float = Field(
        default=50.0,
        gt=0,
        le=100,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "CIRCUIT_BREAKER_FAILURE_RATE_THRESHOLD",
            "APP_CIRCUIT_BREAKER_FAILURE_RATE_THRESHOLD",
        ),
    )
    circuit_breaker_sliding_window_size: int = Field(
        default=10,
        ge=1,
        le=10000,
        validation_alias=AliasChoices(
            "CIRCUIT_BREAKER_SLIDING_WINDOW_SIZE",
            "APP_CIRCUIT_BREAKER_SLIDING_WINDOW_SIZE",
        ),
    )
    circuit_breaker_minimum_calls: int = Field(
        default=5,
        ge=1,
        le=10000,
        validation_alias=AliasChoices(
            "CIRCUIT_BREAKER_MINIMUM_CALLS",
            "APP_CIRCUIT_BREAKER_MINIMUM_CALLS",
        ),
    )
    circuit_breaker_open_duration_seconds: float = Field(
        default=10.0,
        gt=0,
        le=3600,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "CIRCUIT_BREAKER_OPEN_DURATION_SECONDS",
            "APP_CIRCUIT_BREAKER_OPEN_DURATION_SECONDS",
        ),
    )
    circuit_breaker_half_open_max_calls: int = Field(
        default=2,
        ge=1,
        le=1000,
        validation_alias=AliasChoices(
            "CIRCUIT_BREAKER_HALF_OPEN_MAX_CALLS",
            "APP_CIRCUIT_BREAKER_HALF_OPEN_MAX_CALLS",
        ),
    )
    retry_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("RETRY_ENABLED", "APP_RETRY_ENABLED"),
    )
    retry_max_attempts: int = Field(
        default=3,
        ge=1,
        le=10,
        validation_alias=AliasChoices(
            "RETRY_MAX_ATTEMPTS", "APP_RETRY_MAX_ATTEMPTS"
        ),
    )
    retry_initial_delay_seconds: float = Field(
        default=0.2,
        ge=0,
        le=60,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "RETRY_INITIAL_DELAY_SECONDS", "APP_RETRY_INITIAL_DELAY_SECONDS"
        ),
    )
    retry_backoff_multiplier: float = Field(
        default=2.0,
        ge=1,
        le=10,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "RETRY_BACKOFF_MULTIPLIER", "APP_RETRY_BACKOFF_MULTIPLIER"
        ),
    )
    retry_max_delay_seconds: float = Field(
        default=2.0,
        ge=0,
        le=60,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "RETRY_MAX_DELAY_SECONDS", "APP_RETRY_MAX_DELAY_SECONDS"
        ),
    )
    resilience_operation_timeout_seconds: float = Field(
        default=20.0,
        gt=0,
        le=300,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "RESILIENCE_OPERATION_TIMEOUT_SECONDS",
            "APP_RESILIENCE_OPERATION_TIMEOUT_SECONDS",
        ),
    )
    fallback_cache_ttl_seconds: float = Field(
        default=30.0,
        gt=0,
        le=3600,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "FALLBACK_CACHE_TTL_SECONDS", "APP_FALLBACK_CACHE_TTL_SECONDS"
        ),
    )
    fallback_cache_max_entries: int = Field(
        default=256,
        ge=1,
        le=100000,
        validation_alias=AliasChoices(
            "FALLBACK_CACHE_MAX_ENTRIES", "APP_FALLBACK_CACHE_MAX_ENTRIES"
        ),
    )
    otel_tracing_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "OTEL_TRACING_ENABLED", "APP_OTEL_TRACING_ENABLED"
        ),
    )
    otel_service_name: str | None = Field(
        default=None,
        min_length=1,
        validation_alias=AliasChoices(
            "OTEL_SERVICE_NAME", "APP_OTEL_SERVICE_NAME"
        ),
    )
    otel_exporter_otlp_endpoint: AnyHttpUrl = Field(
        default="http://127.0.0.1:4318",
        validation_alias=AliasChoices(
            "OTEL_EXPORTER_OTLP_ENDPOINT",
            "APP_OTEL_EXPORTER_OTLP_ENDPOINT",
        ),
    )
    otel_traces_sampler_probability: float = Field(
        default=1.0,
        ge=0,
        le=1,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "OTEL_TRACES_SAMPLER_PROBABILITY",
            "APP_OTEL_TRACES_SAMPLER_PROBABILITY",
        ),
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
        if self.circuit_breaker_minimum_calls > self.circuit_breaker_sliding_window_size:
            raise ValueError(
                "circuit_breaker_minimum_calls cannot exceed sliding_window_size"
            )
        if self.retry_initial_delay_seconds > self.retry_max_delay_seconds:
            raise ValueError(
                "retry_initial_delay_seconds cannot exceed retry_max_delay_seconds"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
