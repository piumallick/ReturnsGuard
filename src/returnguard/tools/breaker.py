"""A small circuit breaker per dependency (A12). Closed -> open after N failures -> half-open after a cool-down."""

from __future__ import annotations

import time


class CircuitOpen(Exception):
    pass


class CircuitBreaker:
    def __init__(self, name: str, failure_threshold: int = 5, reset_after_s: float = 30.0):
        self.name, self.threshold, self.reset_after = name, failure_threshold, reset_after_s
        self.failures = 0
        self.opened_at: float | None = None

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half_open" if time.monotonic() - self.opened_at >= self.reset_after else "open"

    def before_call(self) -> None:
        if self.state == "open":
            raise CircuitOpen(f"circuit '{self.name}' is open")

    def success(self) -> None:
        self.failures, self.opened_at = 0, None

    def failure(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold or self.state == "half_open":
            self.opened_at = time.monotonic()
