"""Idempotency keys for the interactive endpoint POST /v1/chat/completions.

Modelled on Stripe's idempotency keys. Key gw:idem:{tenant}:{key} holds JSON:

    {"state": "pending", "body_hash": ...}                      while the first request runs
    {"state": "done", "body_hash": ..., "payload": ..., ...}    the stored response, for 24 h

    begin()     claim the key with SET NX. The winner runs the request. A later
                request with the same key gets:
                  422 idempotency_key_reused    if its body differs from the first one
                  409 idempotency_in_progress   while the first is still pending
                  the stored response           (X-Idempotent-Replay: true) once done
    complete()  store the response for 24 h (overwrites "pending" and its short TTL).
    release()   delete the key after a failure, so the client can retry.

The "pending" value expires after the class timeout x 3 (enough for the class
to fail over across all three providers), so a gateway crash between begin()
and complete() can't leave a key stuck. Keys are scoped by tenant.
"""

import hashlib
import json
from typing import Any

from fastapi.responses import JSONResponse

from gateway import redis_client

DONE_TTL_S = 24 * 3600
PENDING_TTL_FACTOR = 3  # pending TTL = class timeout_s x this
MAX_KEY_LEN = 255
REPLAY_HEADER = "X-Idempotent-Replay"


def _key(tenant: str, key: str) -> str:
    return f"gw:idem:{tenant}:{key}"


def body_hash(body: dict[str, Any]) -> str:
    """Stable hash of the request body (key order doesn't matter)."""
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def pending_ttl_s(timeout_s: float) -> int:
    return max(1, int(timeout_s * PENDING_TTL_FACTOR))


def _error(status: int, message: str, code: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": "invalid_request_error", "code": code}},
        headers=headers,
    )


async def begin(tenant: str, key: str, req_hash: str, pending_ttl: int) -> JSONResponse | None:
    """Claim the key. None = claimed, go ahead. Otherwise the response to return as is."""
    r = redis_client.r
    k = _key(tenant, key)
    pending = json.dumps({"state": "pending", "body_hash": req_hash})
    for _ in range(2):  # second pass only if the key expired between SET and GET
        if await r.set(k, pending, nx=True, ex=pending_ttl):
            return None
        raw = await r.get(k)
        if raw is None:
            continue
        data = json.loads(raw)
        if data.get("body_hash") != req_hash:
            return _error(422, "This Idempotency-Key was already used with a different request body.",
                          "idempotency_key_reused")
        if data.get("state") != "done":
            return _error(409, "A request with this Idempotency-Key is still in progress.",
                          "idempotency_in_progress", headers={"Retry-After": "2"})
        return JSONResponse(
            status_code=data.get("status", 200),
            content=data["payload"],
            headers={**data.get("headers", {}), REPLAY_HEADER: "true"},
        )
    return _error(409, "A request with this Idempotency-Key is still in progress.",
                  "idempotency_in_progress", headers={"Retry-After": "2"})


async def complete(
    tenant: str,
    key: str,
    req_hash: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    status: int = 200,
) -> None:
    data = {"state": "done", "body_hash": req_hash, "status": status, "payload": payload, "headers": headers or {}}
    await redis_client.r.set(_key(tenant, key), json.dumps(data), ex=DONE_TTL_S)


async def release(tenant: str, key: str) -> None:
    await redis_client.r.delete(_key(tenant, key))
