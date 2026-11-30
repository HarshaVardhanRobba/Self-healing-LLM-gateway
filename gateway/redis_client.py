"""Shared async Redis client for the gateway.

There is exactly one client per process. A redis.asyncio client owns a
connection pool, so sharing it lets every module (circuit breakers, health
windows, job queue, idempotency keys, usage) reuse the same pooled
connections instead of each opening its own. Import it as:

    from gateway.redis_client import r
"""

import os

import redis.asyncio as redis
from dotenv import load_dotenv
from redis.exceptions import RedisError

# override=False: variables already set (e.g. by docker-compose) win over .env.
load_dotenv(override=False)

REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6380/0")

r: redis.Redis = redis.from_url(
    REDIS_URL,
    decode_responses=True,
    health_check_interval=30,
    socket_timeout=5,
    socket_connect_timeout=5,
)


async def ping_redis() -> bool:
    """Return True if Redis answers PING, False on any connection error."""
    try:
        return bool(await r.ping())
    except (RedisError, OSError):
        return False


async def close_redis() -> None:
    """Close the client and its connection pool (call from FastAPI shutdown)."""
    await r.aclose()
