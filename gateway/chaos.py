"""Fault injection for provider calls, controlled at runtime through /admin/chaos.

Settings live in a Redis hash per provider, gw:chaos:{provider}:
    error_rate   0..1, share of calls that fail
    latency_ms   delay added before every call (counts toward the class timeout)
    error_type   outcome of the injected failure: one of ERROR_TYPES
    expires_at   optional unix time; after it the settings clear themselves

maybe_inject() runs at the start of every provider call, inside the call's
timeout, in every process that imports gateway.providers (the gateway AND the
worker), so both see the same chaos because both read the same Redis. With no
chaos set it costs one HGETALL. A Redis error here never breaks a request.
"""

import asyncio
import logging
import random
import time
from typing import Any

from redis.exceptions import RedisError

from gateway import redis_client

# uvicorn's logger, so chaos lines show up in the gateway's console (and the worker's root handler).
log = logging.getLogger("uvicorn.error")

ERROR_TYPES = ("rate_limit", "timeout", "server_error", "connection", "auth", "content_filter")
_REDIS_ERRORS = (RedisError, OSError, RuntimeError)


def chaos_key(provider: str) -> str:
    return f"gw:chaos:{provider}"


class ChaosError(Exception):
    """An injected failure. providers.classify() returns `outcome` as the call's outcome."""

    def __init__(self, outcome: str) -> None:
        super().__init__(f"chaos: injected {outcome}")
        self.outcome = outcome


async def maybe_inject(provider: str) -> None:
    """Delay and/or fail this call according to the provider's chaos settings."""
    try:
        data = await redis_client.r.hgetall(chaos_key(provider))
    except _REDIS_ERRORS as exc:
        log.warning("[chaos] %s: settings unavailable, injecting nothing: %s", provider, exc)
        return
    if not data:
        return

    expires_at = float(data.get("expires_at") or 0)
    if expires_at and time.time() >= expires_at:
        try:
            await redis_client.r.delete(chaos_key(provider))
        except _REDIS_ERRORS:
            pass
        log.warning("[chaos] %s: expired, cleared", provider)
        return

    latency_ms = int(float(data.get("latency_ms") or 0))
    if latency_ms > 0:
        await asyncio.sleep(latency_ms / 1000)

    error_rate = float(data.get("error_rate") or 0)
    if error_rate > 0 and random.random() < error_rate:
        raise ChaosError(data.get("error_type") or "server_error")


# --- Admin helpers -----------------------------------------------------------------


def describe(settings: dict[str, Any] | None) -> str:
    """One-line summary for logs: 'error_rate=1.0 server_error for 180s'."""
    if not settings:
        return "cleared"
    parts = [f"error_rate={settings['error_rate']} {settings['error_type']}"]
    if settings["latency_ms"]:
        parts.append(f"latency_ms={settings['latency_ms']}")
    remaining = settings.get("seconds_remaining")
    parts.append(f"for {remaining:.0f}s" if remaining is not None else "until cleared")
    return " ".join(parts)


async def set_chaos(
    provider: str,
    error_rate: float,
    latency_ms: int,
    error_type: str,
    duration_s: int | None = None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {"error_rate": error_rate, "latency_ms": latency_ms, "error_type": error_type}
    async with redis_client.r.pipeline(transaction=True) as pipe:
        pipe.delete(chaos_key(provider))
        if duration_s:
            fields["expires_at"] = time.time() + duration_s
            pipe.hset(chaos_key(provider), mapping=fields)
            # Redis drops the key a little after expires_at even if no call reads it.
            pipe.expire(chaos_key(provider), int(duration_s) + 60)
        else:
            pipe.hset(chaos_key(provider), mapping=fields)
        await pipe.execute()
    settings = await get_chaos(provider)
    log.warning("[chaos] %s: %s", provider, describe(settings))
    return settings or {}


async def clear_chaos(provider: str) -> bool:
    removed = bool(await redis_client.r.delete(chaos_key(provider)))
    log.warning("[chaos] %s: cleared", provider)
    return removed


async def get_chaos(provider: str) -> dict[str, Any] | None:
    """Current settings, or None if no chaos is active (expired settings count as none)."""
    data = await redis_client.r.hgetall(chaos_key(provider))
    if not data:
        return None
    expires_at = float(data["expires_at"]) if data.get("expires_at") else None
    now = time.time()
    if expires_at is not None and now >= expires_at:
        return None
    return {
        "error_rate": float(data.get("error_rate") or 0),
        "latency_ms": int(float(data.get("latency_ms") or 0)),
        "error_type": data.get("error_type") or "server_error",
        "expires_at": expires_at,
        "seconds_remaining": round(expires_at - now, 1) if expires_at is not None else None,
    }
