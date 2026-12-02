"""Jobs API: POST /v1/jobs, GET /v1/jobs/{id}, GET /v1/jobs. Redis is fakeredis (conftest)."""

import json

import pytest
from fastapi.testclient import TestClient

from gateway import hooks, jobs, main, redis_client

KEY, OTHER_KEY = "test-key", "other-key"
BODY = {"model": "bulk", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 5}


def headers(key: str = KEY, idem: str | None = "idem-1", **extra: str) -> dict[str, str]:
    h = {"Authorization": f"Bearer {key}", "X-Feature": "test", "X-Request-Id": "req-1", **extra}
    if idem is not None:
        h["Idempotency-Key"] = idem
    return h


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "API_KEYS", {KEY: "tenant-a", OTHER_KEY: "tenant-b"})
    monkeypatch.setattr(hooks, "on_client_result", lambda c, s: None)
    return TestClient(main.app)


# --- Submit ----------------------------------------------------------------------------


async def test_submit_returns_202_and_job_is_queued(client):
    resp = client.post("/v1/jobs", json=BODY, headers=headers(**{"X-Run-Id": "run-9"}))
    assert resp.status_code == 202
    data = resp.json()
    assert data == {"job_id": data["job_id"], "status": "queued", "duplicate": False}
    assert data["job_id"].startswith("job_") and len(data["job_id"]) == 4 + 32
    assert resp.headers["Location"] == f"/v1/jobs/{data['job_id']}"

    assert await redis_client.r.zscore(jobs.QUEUE_KEY, data["job_id"]) is not None
    job = json.loads(await redis_client.r.get(f"gw:job:{data['job_id']}"))
    assert job == {
        "id": data["job_id"],
        "tenant": "tenant-a",
        "feature": "test",
        "request_id": "req-1",
        "run_id": "run-9",
        "idempotency_key": "idem-1",
        "body": BODY,
        "attempt": 0,
        "status": "queued",
        "created_at": job["created_at"],
        "next_run_at": job["created_at"],
        "error": None,
        "last_error": None,
        "result": None,
        "provider": None,
        "model": None,
        "cost_usd": 0.0,
    }
    ttl = await redis_client.r.ttl(f"gw:job:{data['job_id']}")
    assert jobs.JOB_TTL_S - 5 <= ttl <= jobs.JOB_TTL_S


async def test_duplicate_key_returns_same_job_once(client):
    first = client.post("/v1/jobs", json=BODY, headers=headers())
    second = client.post("/v1/jobs", json=BODY, headers=headers())
    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json() == {"job_id": first.json()["job_id"], "status": "queued", "duplicate": True}
    assert await redis_client.r.zcard(jobs.QUEUE_KEY) == 1
    assert len(await redis_client.r.keys("gw:job:*")) == 1
    idem_ttl = await redis_client.r.ttl("gw:jobidem:tenant-a:idem-1")
    assert 604800 - 5 <= idem_ttl <= 604800


async def test_duplicate_reports_current_status(client):
    job_id = client.post("/v1/jobs", json=BODY, headers=headers()).json()["job_id"]
    job = await jobs.load_job(job_id)
    job["status"] = "done"
    await jobs.save_job(job)
    assert client.post("/v1/jobs", json=BODY, headers=headers()).json()["status"] == "done"


async def test_same_key_different_tenants_are_two_jobs(client):
    a = client.post("/v1/jobs", json=BODY, headers=headers(KEY)).json()
    b = client.post("/v1/jobs", json=BODY, headers=headers(OTHER_KEY)).json()
    assert a["job_id"] != b["job_id"]
    assert b["duplicate"] is False
    assert await redis_client.r.zcard(jobs.QUEUE_KEY) == 2


def test_missing_idempotency_key_400(client):
    resp = client.post("/v1/jobs", json=BODY, headers=headers(idem=None))
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "idempotency_key_required"


@pytest.mark.parametrize("body,code", [
    ({**BODY, "model": "nope"}, "unknown_request_class"),
    ({**BODY, "stream": True}, "streaming_not_supported"),
])
async def test_bad_body_400_and_nothing_queued(client, body, code):
    resp = client.post("/v1/jobs", json=body, headers=headers())
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == code
    assert await redis_client.r.zcard(jobs.QUEUE_KEY) == 0


def test_submit_requires_auth(client):
    assert client.post("/v1/jobs", json=BODY, headers={"Idempotency-Key": "k"}).status_code == 401


# --- Poll ------------------------------------------------------------------------------


def test_poll_returns_everything_but_body(client):
    job_id = client.post("/v1/jobs", json=BODY, headers=headers()).json()["job_id"]
    resp = client.get(f"/v1/jobs/{job_id}", headers=headers(idem=None))
    assert resp.status_code == 200
    data = resp.json()
    assert "body" not in data
    assert data["id"] == job_id
    assert data["status"] == "queued"
    assert data["tenant"] == "tenant-a"
    assert data["idempotency_key"] == "idem-1"
    assert data["result"] is None


def test_other_tenant_gets_404(client):
    job_id = client.post("/v1/jobs", json=BODY, headers=headers(KEY)).json()["job_id"]
    resp = client.get(f"/v1/jobs/{job_id}", headers=headers(OTHER_KEY, idem=None))
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "job_not_found"


def test_unknown_job_404(client):
    assert client.get("/v1/jobs/job_missing", headers=headers(idem=None)).status_code == 404


# --- List ------------------------------------------------------------------------------


async def test_list_filters_by_status_and_tenant(client):
    ids = [client.post("/v1/jobs", json=BODY, headers=headers(idem=f"k{i}")).json()["job_id"] for i in range(3)]
    client.post("/v1/jobs", json=BODY, headers=headers(OTHER_KEY, idem="x"))
    done = await jobs.load_job(ids[0])
    done["status"] = "done"
    await jobs.save_job(done)

    all_mine = client.get("/v1/jobs", headers=headers(idem=None)).json()["data"]
    assert [j["id"] for j in all_mine] == list(reversed(ids))  # newest first, tenant-b's job absent
    assert all("body" not in j for j in all_mine)

    queued = client.get("/v1/jobs?status=queued", headers=headers(idem=None)).json()["data"]
    assert {j["id"] for j in queued} == set(ids[1:])
    assert client.get("/v1/jobs?status=done&limit=1", headers=headers(idem=None)).json()["data"][0]["id"] == ids[0]
    assert len(client.get("/v1/jobs?limit=2", headers=headers(idem=None)).json()["data"]) == 2


def test_list_rejects_unknown_status(client):
    resp = client.get("/v1/jobs?status=bogus", headers=headers(idem=None))
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_status"


# --- Helpers ---------------------------------------------------------------------------


async def test_save_job_keeps_ttl_and_ignores_expired_jobs(client):
    job_id = client.post("/v1/jobs", json=BODY, headers=headers()).json()["job_id"]
    await redis_client.r.expire(f"gw:job:{job_id}", 100)
    job = await jobs.load_job(job_id)
    job["status"] = "running"
    assert await jobs.save_job(job) is True
    assert 95 <= await redis_client.r.ttl(f"gw:job:{job_id}") <= 100
    assert (await jobs.load_job(job_id))["status"] == "running"

    await redis_client.r.delete(f"gw:job:{job_id}")
    assert await jobs.save_job(job) is False
    assert await jobs.load_job(job_id) is None  # not resurrected without a TTL


async def test_enqueue(client):
    await jobs.enqueue("job_x", 123.0)
    assert await redis_client.r.zscore(jobs.QUEUE_KEY, "job_x") == 123.0
