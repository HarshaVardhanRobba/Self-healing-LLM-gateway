"""Gateway entry point. Placeholder app so the stack boots; gateway logic comes later."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from gateway.redis_client import close_redis, ping_redis

log = logging.getLogger("uvicorn.error")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    if await ping_redis():
        log.info("Redis reachable")
    else:
        log.warning("Redis NOT reachable; starting anyway")
    yield
    await close_redis()


app = FastAPI(title="Self-Healing LLM Gateway", version="0.1.0", lifespan=lifespan)


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok", "redis": await ping_redis()}
