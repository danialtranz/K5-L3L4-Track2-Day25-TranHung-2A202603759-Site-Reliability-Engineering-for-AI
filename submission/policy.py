"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # fast fallback when primary is degraded/open
    "max_attempts": 3,                   # total tries per model
    "request_timeout_s": 2.0,            # per provider call
    "max_inflight": 12,                  # gateway concurrency cap (C)
    "tenant_rate_per_s": 10.0,           # token-bucket refill per tenant, requests/s (C)
    "tenant_burst": 12,                  # token-bucket capacity per tenant (C)
    "breaker_failure_threshold": 4,      # consecutive failures that open the breaker (B)
    "breaker_reset_s": 3.0,              # how long the breaker stays open (B)
}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    Exponential backoff with full jitter, honouring `retry-after` on 429 while
    capping the delay so retries do not blow the 800 ms TTFT SLO on their own.
    """
    max_delay_s = 0.25
    if retry_after_s is not None and retry_after_s > 0:
        cap = min(float(retry_after_s), max_delay_s)
        return rng.uniform(cap * 0.5, cap)
    base = min(max_delay_s, 0.04 * (2 ** max(0, attempt - 1)))
    return rng.uniform(0.0, base)


def is_retryable(status: int) -> bool:
    """Which provider statuses are worth retrying?

    Retry the transient ones: 429 (rate limit, the provider may send retry-after),
    503 (overloaded), 502/504 (network error or timeout). Do not retry 4xx client
    errors such as 400 (unknown model): the same request fails again the same way.
    """
    return status in (429, 502, 503, 504)


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """Three-state circuit breaker: closed -> open after N consecutive failures
    -> half-open after `reset_s` (allow one probe) -> closed on success or open
    on failure. Thread-safe."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = max(1, int(failure_threshold))
        self.reset_s = float(reset_s)
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_in_flight = False
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at >= self.reset_s:
                    self.state = "half-open"
                    self.probe_in_flight = True
                    return True
                return False
            # half-open: allow only one probe at a time
            if not self.probe_in_flight:
                self.probe_in_flight = True
                return True
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.state = "closed"
                self.failures = 0
                self.probe_in_flight = False
                return
            if self.state == "half-open":
                self.state = "open"
                self.opened_at = now()
                self.probe_in_flight = False
                return
            self.failures += 1
            if self.failures >= self.failure_threshold:
                self.state = "open"
                self.opened_at = now()


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant. Refills `rate_per_s` tokens per
    second up to `burst`; takes one per request; thread-safe."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = float(rate_per_s)
        self.burst = float(burst)
        self.tokens = float(burst)
        self.last_ts = now()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            elapsed = max(0.0, t - self.last_ts)
            self.last_ts = t
            self.tokens = min(self.burst, self.tokens + elapsed * self.rate_per_s)
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Called before a request is admitted. Return True to answer 503 now
    (fast failure) instead of queueing a request that will miss the SLO anyway."""
    if inflight >= int(CONFIG["max_inflight"]):
        return True
    if recent_p95_ttft_ms is not None and recent_p95_ttft_ms > 700.0:
        return True
    return False


def now() -> float:
    return time.monotonic()
