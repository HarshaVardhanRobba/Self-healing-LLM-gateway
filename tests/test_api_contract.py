"""Contract tests for the OpenAI-compatible boundary. route() is faked; no provider is called."""

import fakeredis
import litellm
import pytest
from fastapi.testclient import TestClient

from gateway import hooks, main, redis_client
from gateway.providers import CallResult, ProviderError
from gateway.router import AllProvidersDegraded

KEY, OTHER_KEY = "test-key", "other-key"
HEADERS = {"Authorization": f"Bearer {KEY}", "X-Feature": "test", "X-Request-Id": "req-1"}
BODY = {"model": "fast", "messages": [{"role": "user", "content": "hi"}]}


def fake_result(provider: str = "gemini") -> CallResult:
    resp = litellm.ModelResponse(
        model="fake-model",
        choices=[{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
    )
    return CallResult(resp=resp, provider=provider, model=f"{provider}/fake-model",
                      cost_usd=0.00125, latency_ms=42.4, input_tokens=3, output_tokens=1)


@pytest.fixture
def state(monkeypatch):
    """Fake keys, a fake Redis, and a scriptable fake route() that records its calls."""
    monkeypatch.setattr(main, "API_KEYS", {KEY: "tenant-a", OTHER_KEY: "tenant-b"})
    monkeypatch.setattr(redis_client, "r", fakeredis.FakeAsyncRedis(decode_responses=True))
    s = {"calls": [], "raise": None, "client_results": []}

    async def fake_route(messages, params, cls, ctx):
        s["calls"].append({"messages": messages, "params": params, "cls": cls, "ctx": ctx})
        if s["raise"]:
            raise s["raise"]
        return fake_result()

    monkeypatch.setattr(main, "route", fake_route)
    monkeypatch.setattr(hooks, "on_client_result", lambda c, status: s["client_results"].append((c, status)))
    return s


@pytest.fixture
def client():
    # No context manager: skip the lifespan so tests don't need Redis.
    return TestClient(main.app)


def assert_openai_error(resp, status: int, type_: str, code: str | None = None) -> None:
    assert resp.status_code == status
    error = resp.json()["error"]
    assert set(error) >= {"message", "type", "code"}
    assert error["type"] == type_
    if code is not None:
        assert error["code"] == code


# --- Success ---------------------------------------------------------------


def test_success_body_and_gateway_headers(client, state):
    resp = client.post("/v1/chat/completions", json=BODY, headers=HEADERS)
    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "ok"
    assert resp.headers["X-Gateway-Provider"] == "gemini"
    assert resp.headers["X-Gateway-Model"] == "gemini/fake-model"
    assert resp.headers["X-Gateway-Cost-USD"] == "0.001250"
    assert resp.headers["X-Gateway-Latency-Ms"] == "42"
    assert resp.headers["X-Request-Id"] == "req-1"
    assert state["calls"][0]["cls"].name == "fast"
    assert state["calls"][0]["ctx"].tenant == "tenant-a"
    assert state["client_results"] == [("fast", 200)]


def test_extra_fields_pass_through_unchanged(client, state):
    tools = [{"type": "function", "function": {"name": "f", "parameters": {"type": "object", "properties": {}}}}]
    extra = {"tools": tools, "response_format": {"type": "json_object"}, "max_tokens": 10}
    resp = client.post("/v1/chat/completions", json={**BODY, **extra}, headers=HEADERS)
    assert resp.status_code == 200
    assert state["calls"][0]["params"] == extra


# --- Router errors ---------------------------------------------------------


def test_all_providers_degraded_503(client, state):
    state["raise"] = AllProvidersDegraded("fast", ProviderError("gemini", "timeout"))
    resp = client.post("/v1/chat/completions", json=BODY, headers=HEADERS)
    assert_openai_error(resp, 503, "service_unavailable", "all_providers_degraded")
    assert resp.headers["Retry-After"] == "10"
    assert state["client_results"] == [("fast", 503)]


@pytest.mark.parametrize("outcome", ["bad_request", "context_window", "content_filter"])
def test_caller_side_provider_errors_400(client, state, outcome):
    state["raise"] = ProviderError("gemini", outcome)
    resp = client.post("/v1/chat/completions", json=BODY, headers=HEADERS)
    assert_openai_error(resp, 400, "invalid_request_error", outcome)
    assert state["client_results"] == [("fast", 400)]


def test_other_provider_error_502(client, state):
    state["raise"] = ProviderError("gemini", "server_error")
    resp = client.post("/v1/chat/completions", json=BODY, headers=HEADERS)
    assert_openai_error(resp, 502, "api_error", "server_error")
    assert state["client_results"] == [("fast", 502)]


# --- Boundary checks (route never reached) ---------------------------------


def test_wrong_api_key_401(client, state):
    resp = client.post("/v1/chat/completions", json=BODY, headers={**HEADERS, "Authorization": "Bearer nope"})
    assert_openai_error(resp, 401, "authentication_error")
    assert not state["calls"]


def test_missing_api_key_401(client, state):
    headers = {k: v for k, v in HEADERS.items() if k != "Authorization"}
    assert_openai_error(client.post("/v1/chat/completions", json=BODY, headers=headers), 401, "authentication_error")


@pytest.mark.parametrize("header", ["X-Feature", "X-Request-Id"])
def test_missing_required_header_400(client, state, header):
    headers = {k: v for k, v in HEADERS.items() if k != header}
    assert_openai_error(client.post("/v1/chat/completions", json=BODY, headers=headers), 400, "invalid_request_error")


def test_unknown_class_400(client, state):
    resp = client.post("/v1/chat/completions", json={**BODY, "model": "gpt-4o"}, headers=HEADERS)
    assert_openai_error(resp, 400, "invalid_request_error", "unknown_request_class")
    for name in main.REQUEST_CLASSES:
        assert name in resp.json()["error"]["message"]
    assert not state["calls"]
    assert state["client_results"] == [("gpt-4o", 400)]


def test_stream_rejected_400(client, state):
    resp = client.post("/v1/chat/completions", json={**BODY, "stream": True}, headers=HEADERS)
    assert_openai_error(resp, 400, "invalid_request_error", "streaming_not_supported")
    assert not state["calls"]


def test_empty_messages_422(client, state):
    resp = client.post("/v1/chat/completions", json={**BODY, "messages": []}, headers=HEADERS)
    assert_openai_error(resp, 422, "invalid_request_error")


# --- Per-run usage ---------------------------------------------------------


def test_usage_accumulates_per_run(client, state):
    run = {**HEADERS, "X-Run-Id": "run-1"}
    for _ in range(3):
        assert client.post("/v1/chat/completions", json=BODY, headers=run).status_code == 200

    resp = client.get("/v1/usage/run-1", headers=HEADERS)
    assert resp.status_code == 200
    data = resp.json()
    assert (data["run_id"], data["tenant"], data["calls"]) == ("run-1", "tenant-a", 3)
    assert data["cost_usd"] == pytest.approx(3 * 0.00125)


def test_usage_is_tenant_scoped(client, state):
    client.post("/v1/chat/completions", json=BODY, headers={**HEADERS, "X-Run-Id": "run-1"})
    other = {**HEADERS, "Authorization": f"Bearer {OTHER_KEY}"}
    assert_openai_error(client.get("/v1/usage/run-1", headers=other), 404, "invalid_request_error", "run_not_found")
    assert client.get("/v1/usage/run-1", headers=HEADERS).status_code == 200


def test_usage_requires_auth(client, state):
    assert_openai_error(client.get("/v1/usage/run-1", headers={"X-Feature": "f", "X-Request-Id": "r"}),
                        401, "authentication_error")


def test_no_run_id_records_nothing(client, state):
    client.post("/v1/chat/completions", json=BODY, headers=HEADERS)
    assert_openai_error(client.get("/v1/usage/run-1", headers=HEADERS), 404, "invalid_request_error")


def test_redis_failure_does_not_fail_request(client, state, monkeypatch):
    class BrokenRedis:
        def pipeline(self, *a, **k):
            raise ConnectionRefusedError("redis down")

    monkeypatch.setattr(redis_client, "r", BrokenRedis())
    resp = client.post("/v1/chat/completions", json=BODY, headers={**HEADERS, "X-Run-Id": "run-1"})
    assert resp.status_code == 200
