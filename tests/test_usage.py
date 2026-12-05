"""GET /v1/usage/{run_id}: chat and job calls for the same run add up, scoped by tenant."""

import litellm
import pytest
from fastapi.testclient import TestClient

from gateway import hooks, jobs, main, worker
from gateway.providers import CallResult

KEY, OTHER_KEY = "test-key", "other-key"
HEADERS = {"Authorization": f"Bearer {KEY}", "X-Feature": "test", "X-Request-Id": "req-1", "X-Run-Id": "run-1"}
CHAT = {"model": "smart", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture
def client(monkeypatch):
    served = {"provider": "nvidia_nim"}

    async def fake_route(messages, params, cls, ctx):
        resp = litellm.ModelResponse(
            model="m", choices=[{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        )
        p = served["provider"]
        return CallResult(resp=resp, provider=p, model=f"{p}/m", cost_usd=0.01,
                          latency_ms=1, input_tokens=1, output_tokens=1)

    monkeypatch.setattr(main, "API_KEYS", {KEY: "tenant-a", OTHER_KEY: "tenant-b"})
    monkeypatch.setattr(main, "route", fake_route)
    monkeypatch.setattr(worker, "route", fake_route)
    monkeypatch.setattr(hooks, "on_client_result", lambda c, s: None)
    c = TestClient(main.app)
    c.served = served
    return c


async def test_chat_and_job_for_same_run_add_up(client):
    # 2 interactive calls: one on smart's first choice (nvidia_nim), one failed over to openai.
    assert client.post("/v1/chat/completions", json=CHAT, headers=HEADERS).status_code == 200
    client.served["provider"] = "openai"
    assert client.post("/v1/chat/completions", json=CHAT, headers=HEADERS).status_code == 200

    # 1 job on the same run, served by bulk's first choice (gemini).
    client.served["provider"] = "gemini"
    job_id = client.post("/v1/jobs", json={**CHAT, "model": "bulk"},
                         headers={**HEADERS, "Idempotency-Key": "j1"}).json()["job_id"]
    assert await jobs.claim(job_id)
    await worker.process(job_id)
    assert (await jobs.load_job(job_id))["status"] == "done"

    data = client.get("/v1/usage/run-1", headers=HEADERS).json()
    assert data == {
        "run_id": "run-1",
        "tenant": "tenant-a",
        "cost_usd": pytest.approx(0.03),
        "calls": 3,
        "interactive_calls": 2,
        "job_calls": 1,
        "failovers": 1,
    }


def test_other_tenant_gets_404(client):
    client.post("/v1/chat/completions", json=CHAT, headers=HEADERS)
    other = {**HEADERS, "Authorization": f"Bearer {OTHER_KEY}"}
    resp = client.get("/v1/usage/run-1", headers=other)
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "run_not_found"
