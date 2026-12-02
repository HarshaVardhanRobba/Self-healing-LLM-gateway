"""Per-provider circuit breaker with its state in Redis.

State lives in the hash gw:cb:{provider} with fields:
    state      "closed" | "open" | "half_open"  (a missing hash means closed)
    opened_at  unix time the breaker last opened
    closed_at  unix time the breaker last closed (health is judged only since then)
    probe_ok   successful probes since entering half_open

Keeping it in Redis means every gateway replica sees the same state, and a
restart doesn't forget that a provider is down.

    closed    --(>= MIN_REQUESTS calls and error rate or p95 over budget)-->  open
    open      --(COOLDOWN_S elapsed, checked lazily in state())-->           half_open
    half_open --(PROBES_TO_CLOSE probe successes)-->                         closed
    half_open --(any counted failure)-->                                     open

The breaker is best effort: on a Redis error it logs and behaves as closed, so
a Redis outage never fails a user's request.
"""

import logging
import random
import time
from typing import Literal

from redis.exceptions import RedisError

from gateway import health, metrics
from gateway.config import (
    COOLDOWN_S,
    ERROR_RATE_THRESHOLD,
    MIN_REQUESTS,
    P95_BUDGET_MS,
    PROBE_RATIO,
    PROBES_TO_CLOSE,
)
from gateway.outcomes import COUNTED_FAILURES
from gateway.redis_client import r

# uvicorn's logger, so transitions show up in the gateway's console output.
log = logging.getLogger("uvicorn.error")

CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"
Decision = Literal["allow", "probe", "skip"]
STATES = (CLOSED, OPEN, HALF_OPEN)
GAUGE_VALUE = {
    CLOSED: metrics.CIRCUIT_CLOSED,
    HALF_OPEN: metrics.CIRCUIT_HALF_OPEN,
    OPEN: metrics.CIRCUIT_OPEN,
}

# Redis errors, plus OSError for socket failures and RuntimeError for a client
# bound to another event loop.
_REDIS_ERRORS = (RedisError, OSError, RuntimeError)


def _float(value: str | None) -> float | None:
    return float(value) if value not in (None, "") else None


class CircuitBreaker:
    def __init__(self, provider: str) -> None:
        self.provider = provider
        self.key = f"gw:cb:{provider}"

    # --- State ---------------------------------------------------------------

    async def _read(self) -> dict[str, str]:
        return await r.hgetall(self.key)

    async def state(self) -> str:
        """Current state; moves open -> half_open once the cooldown has passed."""
        data = await self._read()
        current = data.get("state") or CLOSED
        if current not in STATES:
            current = CLOSED
        if current == OPEN:
            opened_at = _float(data.get("opened_at")) or 0.0
            if time.time() - opened_at >= COOLDOWN_S:
                await self._transition(HALF_OPEN, f"cooldown {COOLDOWN_S}s elapsed", from_state=OPEN)
                current = HALF_OPEN
        self._set_gauge(current)
        return current

    async def decide(self) -> Decision:
        """"allow" (closed), "probe" (half_open, picked as a probe) or "skip".

        half_open lets PROBE_RATIO of requests through as probes.
        """
        try:
            current = await self.state()
        except _REDIS_ERRORS as exc:
            log.warning("[breaker] %s state unavailable, treating as closed: %s", self.provider, exc)
            return "allow"
        if current == CLOSED:
            return "allow"
        if current == HALF_OPEN:
            return "probe" if random.random() < PROBE_RATIO else "skip"
        return "skip"

    async def allow(self) -> bool:
        """May a request go to this provider (normally or as a probe)?"""
        return await self.decide() != "skip"

    async def on_result(self, outcome: str) -> None:
        """Feed one call outcome to the breaker. Never raises on Redis errors."""
        try:
            await self._on_result(outcome)
        except _REDIS_ERRORS as exc:
            log.warning("[breaker] %s result not recorded (%s): %s", self.provider, outcome, exc)

    async def _on_result(self, outcome: str) -> None:
        failed = outcome in COUNTED_FAILURES
        current = await self.state()

        if current == HALF_OPEN:
            if failed:
                await self._transition(OPEN, f"probe failed ({outcome})", from_state=HALF_OPEN)
                return
            probe_ok = await r.hincrby(self.key, "probe_ok", 1)
            if probe_ok >= PROBES_TO_CLOSE:
                await self._transition(CLOSED, f"{probe_ok} probes succeeded", from_state=HALF_OPEN)
            return

        if current == CLOSED:
            data = await self._read()
            snap = await health.snapshot(self.provider, since=_float(data.get("closed_at")))
            total = snap["total"]
            if total < MIN_REQUESTS:
                return
            if snap["error_rate"] >= ERROR_RATE_THRESHOLD:
                reason = f"error rate {snap['error_rate']:.0%} ({total} calls)"
            elif (snap["p95_ms"] or 0) > P95_BUDGET_MS:
                reason = f"p95 {snap['p95_ms']}ms > {P95_BUDGET_MS:.0f}ms budget ({total} calls)"
            else:
                return
            await self._transition(OPEN, reason, from_state=CLOSED)

        # OPEN: nothing to do; calls that were already in flight don't matter.

    async def _transition(self, new_state: str, reason: str, from_state: str | None = None) -> None:
        now = time.time()
        fields: dict[str, str | float | int] = {"state": new_state}
        if new_state == CLOSED:
            fields["closed_at"] = now
        elif new_state == OPEN:
            fields["opened_at"] = now
            fields["probe_ok"] = 0
        elif new_state == HALF_OPEN:
            fields["probe_ok"] = 0
        await r.hset(self.key, mapping=fields)

        metrics.gw_breaker_transitions_total.labels(provider=self.provider, to_state=new_state).inc()
        self._set_gauge(new_state)
        level = logging.WARNING if new_state == OPEN else logging.INFO
        log.log(
            level, "[breaker] %s %s -> %s: %s",
            self.provider, (from_state or "?").upper(), new_state.upper(), reason,
        )

    def _set_gauge(self, state: str) -> None:
        metrics.gw_circuit_state.labels(provider=self.provider).set(GAUGE_VALUE[state])

    # --- Admin ---------------------------------------------------------------

    async def reset(self) -> None:
        """Force closed and forget earlier failures (for demos and tests)."""
        data = await self._read()
        await self._transition(CLOSED, "manual reset", from_state=data.get("state") or CLOSED)

    async def describe(self) -> dict:
        current = await self.state()
        data = await self._read()
        opened_at = _float(data.get("opened_at"))
        until_half_open = None
        if current == OPEN and opened_at is not None:
            until_half_open = max(0.0, round(COOLDOWN_S - (time.time() - opened_at), 1))
        return {
            "provider": self.provider,
            "state": current,
            "opened_at": opened_at,
            "closed_at": _float(data.get("closed_at")),
            "probe_ok": int(data.get("probe_ok") or 0),
            "seconds_until_half_open": until_half_open,
        }


_breakers: dict[str, CircuitBreaker] = {}


def get_breaker(provider: str) -> CircuitBreaker:
    """Return the one cached breaker for this provider."""
    if provider not in _breakers:
        _breakers[provider] = CircuitBreaker(provider)
    return _breakers[provider]
