from __future__ import annotations

import asyncio
import argparse
import ipaddress
import json
import logging
import socket
from datetime import datetime, timezone
from typing import Any

import uvicorn

from school_discovery.app import create_app
from school_discovery.config import Settings, get_settings
from school_discovery.consul import ConsulError

logger = logging.getLogger(__name__)


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in ("event", "service_name", "instance_id", "address", "port"):
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLogFormatter())
    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(logging.INFO)


def bind_listener(host: str, port: int) -> tuple[socket.socket, int]:
    address_family = (
        socket.AF_INET6
        if ipaddress.ip_address(host).version == 6
        else socket.AF_INET
    )
    listener = socket.socket(address_family, socket.SOCK_STREAM)
    try:
        listener.bind((host, port))
        return listener, listener.getsockname()[1]
    except Exception:
        listener.close()
        raise


async def run(settings: Settings) -> None:
    listener, listening_port = bind_listener(
        settings.service_host, settings.service_port
    )
    try:
        app = create_app(settings)
        app.state.listening_port = listening_port
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=settings.service_host,
                port=listening_port,
                log_level="info",
                log_config=None,
            )
        )
        serve_task = asyncio.create_task(server.serve(sockets=[listener]))
        while not server.started:
            if serve_task.done():
                await serve_task
                raise RuntimeError("Uvicorn stopped before its listener became ready")
            await asyncio.sleep(0.01)

        service_id = app.state.instance_id
        try:
            await app.state.consul_client.register_service(
                service_name=settings.service_name,
                service_id=service_id,
                address=settings.service_host,
                port=listening_port,
                check_interval=settings.health_check_interval,
                check_timeout=settings.health_check_timeout,
                deregister_after=settings.health_check_deregister_after,
            )
        except ConsulError:
            logger.exception(
                "Consul registration failed; stopping service",
                extra={
                    "event": "registration_failed",
                    "service_name": settings.service_name,
                    "instance_id": service_id,
                    "address": settings.service_host,
                    "port": listening_port,
                },
            )
            server.should_exit = True
            await serve_task
            raise

        app.state.service_id = service_id
        logger.info(
            "Service registered",
            extra={
                "event": "service_registered",
                "service_name": settings.service_name,
                "instance_id": service_id,
                "address": settings.service_host,
                "port": listening_port,
            },
        )
        await serve_task
    finally:
        listener.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one school microservice")
    parser.add_argument("--service-name")
    parser.add_argument("--port", type=int)
    parser.add_argument("--process-token", help=argparse.SUPPRESS)
    args = parser.parse_args()

    base_settings = get_settings()
    settings = Settings(
        service_name=args.service_name or base_settings.service_name,
        service_host=base_settings.service_host,
        service_port=(
            base_settings.service_port if args.port is None else args.port
        ),
        consul_url=base_settings.consul_url,
        consul_timeout_seconds=base_settings.consul_timeout_seconds,
        discovery_cache_ttl_seconds=base_settings.discovery_cache_ttl_seconds,
        http_connect_timeout_seconds=base_settings.http_connect_timeout_seconds,
        http_read_timeout_seconds=base_settings.http_read_timeout_seconds,
        http_pool_timeout_seconds=base_settings.http_pool_timeout_seconds,
        gateway_rate_limit_requests=base_settings.gateway_rate_limit_requests,
        gateway_rate_limit_window_seconds=(
            base_settings.gateway_rate_limit_window_seconds
        ),
        enable_dev_metrics=base_settings.enable_dev_metrics,
        health_check_interval=base_settings.health_check_interval,
        health_check_timeout=base_settings.health_check_timeout,
        health_check_deregister_after=base_settings.health_check_deregister_after,
    )
    configure_logging()
    asyncio.run(run(settings))
