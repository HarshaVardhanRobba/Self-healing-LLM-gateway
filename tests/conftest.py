"""Shared fixtures."""

import fakeredis
import pytest

from gateway import breaker, health, redis_client


@pytest.fixture(autouse=True)
def fake_state_redis(monkeypatch):
    """Keep all Redis state (health, breakers, usage, jobs, idempotency) in a fresh fakeredis per test.

    Without this, tests that go through call_provider or the API would write to
    (and could trip breakers in) a real local Redis.
    """
    fake = fakeredis.FakeAsyncRedis(decode_responses=True)
    monkeypatch.setattr(health, "r", fake)
    monkeypatch.setattr(breaker, "r", fake)
    monkeypatch.setattr(redis_client, "r", fake)
    return fake
