"""Gateway entry point: OpenAI-compatible request boundary, health checks and /metrics.

Run with a single uvicorn worker process (no --workers N): Prometheus metrics
are per-process in-memory counters, and multiple processes would need
prometheus_client multiprocess mode. See gateway/metrics.py.
"""

import logging
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException

from gateway import breaker, health, hooks, metrics, redis_client  # noqa: F401 - metrics registers the collectors
from gateway.config import ADMIN_KEY, API_KEYS, PROVIDERS, REQUEST_CLASSES
from gateway.providers import CallResult, ProviderError
from gateway.redis_client import close_redis, ping_redis
from gateway.router import AllProvidersDegraded, route

log = logging.getLogger("uvicorn.error")


class _SkipMetricsAccessLog(logging.Filter):
    """Drop uvicorn access-log lines for GET /metrics (Prometheus scrapes every 5 s)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        path = args[2] if isinstance(args, tuple) and len(args) >= 3 else ""
        return not (isinstance(path, str) and path.split("?", 1)[0] == "/metrics")


logging.getLogger("uvicorn.access").addFilter(_SkipMetricsAccessLog())

USAGE_TTL_S = 7 * 24 * 3600


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    if await ping_redis():
        log.info("Redis reachable")
    else:
        log.warning("Redis NOT reachable; starting anyway")
    yield
    await close_redis()


app = FastAPI(title="Self-Healing LLM Gateway", version="0.1.0", lifespan=lifespan)


# --- OpenAI-style errors ---------------------------------------------------


def openai_error(
    status: int,
    message: str,
    type: str,
    code: str,
    headers: dict[str, str] | None = None,
) -> HTTPException:
    """Build an HTTPException whose handler renders the OpenAI error shape."""
    return HTTPException(
        status_code=status, detail={"message": message, "type": type, "code": code}, headers=headers
    )


def _default_type(status: int) -> str:
    if status == 401:
        return "authentication_error"
    if status in (400, 404, 405, 422):
        return "invalid_request_error"
    return "api_error"


@app.exception_handler(HTTPException)
async def _http_exception(_: Request, exc: HTTPException) -> JSONResponse:
    if isinstance(exc.detail, dict) and "message" in exc.detail:
        error = exc.detail
    else:
        error = {"message": str(exc.detail), "type": _default_type(exc.status_code), "code": None}
    return JSONResponse(status_code=exc.status_code, content={"error": error}, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    first = exc.errors()[0] if exc.errors() else {}
    field = ".".join(str(p) for p in first.get("loc", ()) if p != "body")
    message = f"Invalid request: {field + ': ' if field else ''}{first.get('msg', 'malformed body')}"
    return JSONResponse(
        status_code=422,
        content={"error": {"message": message, "type": "invalid_request_error", "code": "invalid_request"}},
    )


def _error_for_provider(exc: ProviderError) -> HTTPException:
    if exc.outcome in ("bad_request", "context_window"):
        return openai_error(400, str(exc), "invalid_request_error", exc.outcome)
    if exc.outcome == "content_filter":
        return openai_error(400, "Request refused by every provider's content filter.", "invalid_request_error", "content_filter")
    return openai_error(502, f"Upstream provider {exc.provider} failed: {exc.outcome}", "api_error", exc.outcome)


# --- Request model and context --------------------------------------------


class ChatBody(BaseModel):
    """OpenAI chat request. Unknown fields (tools, tool_choice, response_format,
    max_tokens, temperature, top_p, stop, ...) are kept and passed through."""

    model_config = ConfigDict(extra="allow")

    model: str  # a request class name, never a real model
    messages: list[dict] = Field(min_length=1)
    stream: bool = False

    def passthrough_params(self) -> dict[str, Any]:
        return self.model_dump(exclude={"model", "messages", "stream"}, exclude_none=True)


@dataclass(frozen=True)
class Ctx:
    tenant: str
    feature: str
    request_id: str
    run_id: str | None = None


async def require_ctx(
    authorization: str | None = Header(default=None),
    x_feature: str | None = Header(default=None),
    x_request_id: str | None = Header(default=None),
    x_run_id: str | None = Header(default=None),
) -> Ctx:
    # The tenant comes only from the API key, never from a client-supplied header.
    scheme, _, key = (authorization or "").partition(" ")
    tenant = API_KEYS.get(key.strip()) if scheme.lower() == "bearer" else None
    if not tenant:
        raise openai_error(401, "Invalid or missing API key.", "authentication_error", "invalid_api_key")
    if not (x_feature or "").strip():
        raise openai_error(400, "Missing required header X-Feature.", "invalid_request_error", "missing_header")
    if not (x_request_id or "").strip():
        raise openai_error(400, "Missing required header X-Request-Id.", "invalid_request_error", "missing_header")
    return Ctx(
        tenant=tenant,
        feature=x_feature.strip(),
        request_id=x_request_id.strip(),
        run_id=(x_run_id or "").strip() or None,
    )


async def require_admin(x_admin_key: str | None = Header(default=None)) -> None:
    # An empty ADMIN_KEY disables the admin endpoints rather than opening them.
    if not ADMIN_KEY or not secrets.compare_digest((x_admin_key or "").encode(), ADMIN_KEY.encode()):
        raise openai_error(403, "Invalid or missing X-Admin-Key.", "permission_error", "forbidden")


# --- Per-run usage ---------------------------------------------------------


def _usage_key(tenant: str, run_id: str) -> str:
    return f"gw:usage:{tenant}:{run_id}"


async def _record_usage(ctx: Ctx, result: CallResult) -> None:
    """Add this call to the run's totals. Never fails the user's request."""
    if not ctx.run_id:
        return
    key = _usage_key(ctx.tenant, ctx.run_id)
    try:
        async with redis_client.r.pipeline(transaction=True) as pipe:
            pipe.hincrbyfloat(key, "cost_usd", result.cost_usd)
            pipe.hincrby(key, "calls", 1)
            pipe.expire(key, USAGE_TTL_S)
            await pipe.execute()
    except (RedisError, OSError) as exc:
        log.warning("usage not recorded for run %s: %s", ctx.run_id, exc)


# --- Routes ----------------------------------------------------------------


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok", "redis": await ping_redis()}


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/health/providers")
async def health_providers() -> dict:
    """Sliding-window stats per provider. No auth: it holds no tenant data."""
    return await health.all_snapshots()


# --- Admin ----------------------------------------------------------------


@app.get("/admin/breakers", dependencies=[Depends(require_admin)])
async def admin_breakers() -> dict:
    return {p: await breaker.get_breaker(p).describe() for p in PROVIDERS}


@app.post("/admin/breakers/{provider}/reset", dependencies=[Depends(require_admin)])
async def admin_reset_breaker(provider: str) -> dict:
    if provider not in PROVIDERS:
        raise openai_error(404, f"Unknown provider {provider!r}. Valid: {', '.join(PROVIDERS)}.",
                           "invalid_request_error", "unknown_provider")
    b = breaker.get_breaker(provider)
    await b.reset()
    return await b.describe()


@app.post("/v1/chat/completions")
async def chat_completions(body: ChatBody, ctx: Ctx = Depends(require_ctx)) -> JSONResponse:
    started = time.perf_counter()
    cls = REQUEST_CLASSES.get(body.model)  # type: ignore[call-overload]
    class_name = cls.name if cls else body.model
    status = 500
    result: CallResult | None = None

    try:
        if cls is None:
            status = 400
            raise openai_error(
                400,
                f"Unknown request class {body.model!r}. Valid classes: {', '.join(REQUEST_CLASSES)}.",
                "invalid_request_error",
                "unknown_request_class",
            )
        if body.stream:
            status = 400
            raise openai_error(400, "stream=true is not supported yet.", "invalid_request_error", "streaming_not_supported")

        try:
            result = await route(body.messages, body.passthrough_params(), cls, ctx)
        except AllProvidersDegraded as exc:
            status = 503
            raise openai_error(
                503, str(exc), "service_unavailable", "all_providers_degraded", headers={"Retry-After": "10"}
            ) from exc
        except ProviderError as exc:
            http_exc = _error_for_provider(exc)
            status = http_exc.status_code
            raise http_exc from exc

        status = 200
        await _record_usage(ctx, result)
        return JSONResponse(
            content=result.resp.model_dump(),
            headers={
                "X-Gateway-Provider": result.provider,
                "X-Gateway-Model": result.model,
                "X-Gateway-Cost-USD": f"{result.cost_usd:.6f}",
                "X-Gateway-Latency-Ms": f"{result.latency_ms:.0f}",
                "X-Request-Id": ctx.request_id,
            },
        )
    finally:
        hooks.on_client_result(class_name, status)
        failover = bool(result and cls and result.provider != cls.deployments[0].provider)
        log.info(
            "chat tenant=%s feature=%s request_id=%s class=%s provider=%s failover=%s cost_usd=%.6f status=%d latency_ms=%d",
            ctx.tenant, ctx.feature, ctx.request_id, class_name,
            result.provider if result else "-", "yes" if failover else "no",
            result.cost_usd if result else 0.0, status, (time.perf_counter() - started) * 1000,
        )


@app.get("/v1/usage/{run_id}")
async def get_usage(run_id: str, ctx: Ctx = Depends(require_ctx)) -> dict:
    # The key includes the caller's tenant, so a tenant can only read its own runs.
    data = await redis_client.r.hgetall(_usage_key(ctx.tenant, run_id))
    if not data:
        raise openai_error(404, f"No usage recorded for run {run_id!r}.", "invalid_request_error", "run_not_found")
    return {
        "run_id": run_id,
        "tenant": ctx.tenant,
        "cost_usd": float(data.get("cost_usd", 0.0)),
        "calls": int(data.get("calls", 0)),
    }
