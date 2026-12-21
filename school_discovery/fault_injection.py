from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import httpx


class FaultAction(StrEnum):
    RESPONSE = "response"
    CONNECT_ERROR = "connect_error"
    READ_TIMEOUT = "read_timeout"


@dataclass(frozen=True)
class FaultStep:
    action: FaultAction = FaultAction.RESPONSE
    status_code: int = 200
    payload: Mapping[str, Any] | None = None
    delay_seconds: float = 0.0

    def __post_init__(self) -> None:
        if not 100 <= self.status_code <= 599:
            raise ValueError("status_code must be between 100 and 599")
        if self.delay_seconds < 0:
            raise ValueError("delay_seconds must not be negative")


class ScriptedFaultTransport:
    """Explicit test-only HTTPX handler for deterministic downstream faults.

    It is not installed by production applications and creates no public endpoint.
    """

    def __init__(
        self,
        steps: Sequence[FaultStep],
        *,
        default: FaultStep | None = None,
    ) -> None:
        self._steps = tuple(steps)
        self._default = default or FaultStep()
        self._index = 0
        self._lock = asyncio.Lock()
        self.requests: list[httpx.Request] = []
        self.selected_steps: list[FaultStep] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        async with self._lock:
            self.requests.append(request)
            if self._index < len(self._steps):
                step = self._steps[self._index]
                self._index += 1
            else:
                step = self._default
            self.selected_steps.append(step)

        if step.delay_seconds > 0:
            deadline = time.monotonic() + step.delay_seconds
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(remaining)
        if step.action is FaultAction.CONNECT_ERROR:
            raise httpx.ConnectError("Injected test connection failure", request=request)
        if step.action is FaultAction.READ_TIMEOUT:
            raise httpx.ReadTimeout("Injected test read timeout", request=request)
        return httpx.Response(
            status_code=step.status_code,
            json=dict(step.payload) if step.payload is not None else {},
            request=request,
        )
