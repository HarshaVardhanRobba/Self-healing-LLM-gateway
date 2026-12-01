"""Shared fixtures."""

import fakeredis
import pytest

from gateway import breaker, health


@pytest.fixture(autouse=True)
def fake_state_redis(monkeypatch):
    """Keep health windows and breaker state in a fresh fakeredis per test.

    hooks.on_outcome writes to both, so without this any test that goes through
    call_provider would write to (and could trip breakers in) a real local Redis.
    """
    fake = fakeredis.FakeAsyncRedis(decode_responses=True)
    monkeypatch.setattr(health, "r", fake)
    monkeypatch.setattr(breaker, "r", fake)
    return fake
