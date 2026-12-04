"""Gateway entry point: OpenAI-compatible chat, deferrable jobs, usage, health checks and /metrics.

Run with a single uvicorn worker process (no --workers N): Prometheus metrics
are per-process in-memory counters, and multiple processes would need
prometheus_client multiprocess mode. See gateway/metrics.py.
"""

import logging
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException

from gateway import breaker, chaos, health, hooks, idempotency, jobs, metrics, usage  # noqa: F401 - metrics registers the collectors
from gateway.config import ADMIN_KEY, API_KEYS, PROVIDERS, REQUEST_CLASSES
from gateway.providers import CallResult, ProviderError
from gateway.redis_client import close_redis, ping_redis
from gateway.router import AllProvidersDegraded, route
from gateway.schemas import ChatBody, Ctx  # noqa: F401 - Ctx re-exported for existing imports

log = logging.getLogger("uvicorn.error")


class _SkipMetricsAccessLog(logging.Filter):
    """Drop uvicorn access-log lines for GET /metrics (Prometheus scrapes every 5 s)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        path = args[2] if isinstance(args, tuple) and len(args) >= 3 else ""
        return not (isinstance(path, str) and path.split("?", 1)[0] == "/metrics")


logging.getLogger("uvicorn.access").addFilter(_SkipMetricsAccessLog())

# Redis errors, plus OSError for socket failures.
_REDIS_ERRORS = (RedisError, OSError)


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


# --- Request context ------------------------------------------------------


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


def _idempotency_key(raw: str | None, required: bool) -> str | None:
    key = (raw or "").strip()
    if not key:
        if required:
            raise openai_error(400, "Missing required header Idempotency-Key.",
                               "invalid_request_error", "idempotency_key_required")
        return None
    if len(key) > idempotency.MAX_KEY_LEN:
        raise openai_error(400, f"Idempotency-Key longer than {idempotency.MAX_KEY_LEN} characters.",
                           "invalid_request_error", "invalid_idempotency_key")
    return key


def _check_class(body: ChatBody):
    cls = REQUEST_CLASSES.get(body.model)  # type: ignore[call-overload]
    if cls is None:
        raise openai_error(
            400,
            f"Unknown request class {body.model!r}. Valid classes: {', '.join(REQUEST_CLASSES)}.",
            "invalid_request_error",
            "unknown_request_class",
        )
    if body.stream:
        raise openai_error(400, "stream=true is not supported yet.", "invalid_request_error", "streaming_not_supported")
    return cls


async def require_admin(x_admin_key: str | None = Header(default=None)) -> None:
    # An empty ADMIN_KEY disables the admin endpoints rather than opening them.
    if not ADMIN_KEY or not secrets.compare_digest((x_admin_key or "").encode(), ADMIN_KEY.encode()):
        raise openai_error(403, "Invalid or missing X-Admin-Key.", "permission_error", "forbidden")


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


class ChaosBody(BaseModel):
    """POST /admin/chaos/{provider}. Unknown fields are rejected so typos don't silently do nothing."""

    model_config = ConfigDict(extra="forbid")

    error_rate: float = Field(ge=0, le=1)
    latency_ms: int = Field(default=0, ge=0, le=120_000)
    error_type: Literal["rate_limit", "timeout", "server_error", "connection", "auth", "content_filter"] = "server_error"
    duration_s: int | None = Field(default=None, gt=0, le=86_400)  # None = until cleared


def _known_provider(provider: str) -> None:
    if provider not in PROVIDERS:
        raise openai_error(404, f"Unknown provider {provider!r}. Valid: {', '.join(PROVIDERS)}.",
                           "invalid_request_error", "unknown_provider")


@app.get("/admin/chaos", dependencies=[Depends(require_admin)])
async def admin_get_chaos() -> dict:
    """Active chaos per provider (null = none)."""
    return {p: await chaos.get_chaos(p) for p in PROVIDERS}


@app.post("/admin/chaos/{provider}", dependencies=[Depends(require_admin)])
async def admin_set_chaos(provider: str, body: ChaosBody) -> dict:
    _known_provider(provider)
    settings = await chaos.set_chaos(provider, body.error_rate, body.latency_ms, body.error_type, body.duration_s)
    return {"provider": provider, "chaos": settings}


@app.delete("/admin/chaos/{provider}", dependencies=[Depends(require_admin)])
async def admin_clear_chaos(provider: str) -> dict:
    _known_provider(provider)
    removed = await chaos.clear_chaos(provider)
    return {"provider": provider, "chaos": None, "was_active": removed}


@app.post("/v1/chat/completions")
async def chat_completions(
    body: ChatBody,
    ctx: Ctx = Depends(require_ctx),
    idempotency_key: str | None = Header(default=None),
) -> Response:
    started = time.perf_counter()
    class_name = body.model
    status = 500
    result: CallResult | None = None
    idem_key: str | None = None
    req_hash = ""
    claimed = completed = False

    try:
        try:
            idem_key = _idempotency_key(idempotency_key, required=False)
            cls = _check_class(body)
        except HTTPException as exc:
            status = exc.status_code
            raise
        class_name = cls.name

        if idem_key:
            req_hash = idempotency.body_hash(body.model_dump(exclude_none=True))
            try:
                early = await idempotency.begin(
                    ctx.tenant, idem_key, req_hash, idempotency.pending_ttl_s(cls.timeout_s)
                )
            except _REDIS_ERRORS as exc:
                # Fail open: idempotency is best effort when Redis is down.
                log.warning("idempotency unavailable, running without it: %s", exc)
            else:
                if early is not None:  # replay, 409 in progress, or 422 reused key
                    status = early.status_code
                    return early
                claimed = True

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
        failover = result.provider != cls.deployments[0].provider
        await usage.record_usage(ctx.tenant, ctx.run_id, result.cost_usd, source="interactive", failover=failover)
        payload = result.resp.model_dump()
        headers = {
            "X-Gateway-Provider": result.provider,
            "X-Gateway-Model": result.model,
            "X-Gateway-Cost-USD": f"{result.cost_usd:.6f}",
            "X-Gateway-Latency-Ms": f"{result.latency_ms:.0f}",
            "X-Request-Id": ctx.request_id,
        }
        if claimed:
            try:
                await idempotency.complete(ctx.tenant, idem_key, req_hash, payload, headers)
                completed = True
            except _REDIS_ERRORS as exc:
                log.warning("idempotent response not stored for key %s: %s", idem_key, exc)
        return JSONResponse(content=payload, headers=headers)
    finally:
        if claimed and not completed:
            # Failed (or couldn't store the response): free the key so the client can retry.
            try:
                await idempotency.release(ctx.tenant, idem_key)
            except _REDIS_ERRORS as exc:
                log.warning("idempotency key %s not released (pending value will expire): %s", idem_key, exc)
        hooks.on_client_result(class_name, status)
        cls_obj = REQUEST_CLASSES.get(class_name)  # type: ignore[call-overload]
        failover = bool(result and cls_obj and result.provider != cls_obj.deployments[0].provider)
        log.info(
            "chat tenant=%s feature=%s request_id=%s class=%s provider=%s failover=%s cost_usd=%.6f status=%d latency_ms=%d",
            ctx.tenant, ctx.feature, ctx.request_id, class_name,
            result.provider if result else "-", "yes" if failover else "no",
            result.cost_usd if result else 0.0, status, (time.perf_counter() - started) * 1000,
        )


# --- Deferrable jobs ----------------------------------------------------------


@app.post("/v1/jobs", status_code=202)
async def submit_job(
    body: ChatBody,
    ctx: Ctx = Depends(require_ctx),
    idempotency_key: str | None = Header(default=None),
) -> JSONResponse:
    """Queue a chat request for the background worker. Same body as /v1/chat/completions.

    202 for a new job. 200 with duplicate=true if this Idempotency-Key was
    already used: the existing job is returned and no new one is created.
    """
    key = _idempotency_key(idempotency_key, required=True)
    _check_class(body)
    job, job_id, duplicate = await jobs.submit(ctx, body.model_dump(exclude={"stream"}, exclude_none=True), key)
    status = job["status"] if job else jobs.QUEUED
    log.info("job submitted tenant=%s feature=%s request_id=%s job_id=%s duplicate=%s",
             ctx.tenant, ctx.feature, ctx.request_id, job_id, duplicate)
    return JSONResponse(
        status_code=200 if duplicate else 202,
        content={"job_id": job_id, "status": status, "duplicate": duplicate},
        headers={"Location": f"/v1/jobs/{job_id}"},
    )


@app.get("/v1/jobs")
async def list_jobs(
    ctx: Ctx = Depends(require_ctx),
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict:
    """The caller's jobs, newest first, optionally filtered by status."""
    if status is not None and status not in jobs.STATUSES:
        raise openai_error(400, f"Unknown status {status!r}. Valid: {', '.join(jobs.STATUSES)}.",
                           "invalid_request_error", "invalid_status")
    return {"object": "list", "data": await jobs.list_jobs(ctx.tenant, status, limit)}


@app.get("/v1/jobs/{job_id}")
async def get_job(job_id: str, ctx: Ctx = Depends(require_ctx)) -> dict:
    job = await jobs.load_job(job_id)
    # Another tenant's job looks exactly like a missing one.
    if job is None or job.get("tenant") != ctx.tenant:
        raise openai_error(404, f"No job {job_id!r}.", "invalid_request_error", "job_not_found")
    return jobs.public_view(job)


@app.get("/v1/usage/{run_id}")
async def get_usage(run_id: str, ctx: Ctx = Depends(require_ctx)) -> dict:
    # The key includes the caller's tenant, so a tenant can only read its own runs.
    data = await usage.get_usage(ctx.tenant, run_id)
    if data is None:
        raise openai_error(404, f"No usage recorded for run {run_id!r}.", "invalid_request_error", "run_not_found")
    return data
