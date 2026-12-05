"""Per-provider sliding health window (gateway.health) against fakeredis."""

import fakeredis
import pytest

from gateway import health
from gateway.config import WINDOW_S

T0 = 1_700_000_000.0


@pytest.fixture
def clock(monkeypatch):
    """Controllable time.time() inside gateway.health; also swap in fakeredis."""
    monkeypatch.setattr(health, "r", fakeredis.FakeAsyncRedis(decode_responses=True))
    state = {"now": T0}
    monkeypatch.setattr(health.time, "time", lambda: state["now"])
    return state


async def test_error_rate_counts_timeouts(clock):
    for _ in range(8):
        await health.record("openai", "success", 100)
    for _ in range(2):
        await health.record("openai", "timeout", 100)
    snap = await health.snapshot("openai")
    assert snap["total"] == 10
    assert snap["error_rate"] == pytest.approx(0.2)
    assert snap["by_outcome"] == {"success": 8, "timeout": 2}
    assert snap["window_s"] == WINDOW_S


async def test_caller_side_outcomes_do_not_hurt_health(clock):
    await health.record("gemini", "success", 50)
    await health.record("gemini", "bad_request", 50)
    await health.record("gemini", "content_filter", 50)
    await health.record("gemini", "context_window", 50)
    snap = await health.snapshot("gemini")
    assert snap["total"] == 4
    assert snap["error_rate"] == 0.0


async def test_entries_older_than_window_are_excluded(clock):
    await health.record("nvidia_nim", "timeout", 100)
    clock["now"] = T0 + WINDOW_S + 1
    await health.record("nvidia_nim", "success", 100)
    snap = await health.snapshot("nvidia_nim")
    assert snap["total"] == 1
    assert snap["by_outcome"] == {"success": 1}
    assert snap["error_rate"] == 0.0


async def test_since_excludes_earlier_entries(clock):
    await health.record("openai", "timeout", 100)
    clock["now"] = T0 + 10
    await health.record("openai", "success", 100)
    snap = await health.snapshot("openai", since=T0 + 5)
    assert snap["total"] == 1
    assert snap["by_outcome"] == {"success": 1}


async def test_percentiles_nearest_rank(clock):
    for latency in range(1, 101):  # 1..100 ms, recorded in order
        await health.record("openai", "success", latency)
    snap = await health.snapshot("openai")
    assert snap["p50_ms"] == 50
    assert snap["p95_ms"] == 95
    assert snap["p99_ms"] == 99


async def test_p95_small_unsorted_list(clock):
    # 20 values: nearest rank for p95 is ceil(0.95 * 20) = 19th smallest.
    latencies = [500, 10, 40, 30, 20, 900, 60, 70, 80, 90, 100, 110, 120, 130, 140, 150, 160, 170, 180, 50]
    for latency in latencies:
        await health.record("openai", "success", latency)
    snap = await health.snapshot("openai")
    assert snap["p95_ms"] == sorted(latencies)[18] == 500


async def test_empty_provider(clock):
    snap = await health.snapshot("nobody")
    assert snap["total"] == 0
    assert snap["error_rate"] == 0.0
    assert snap["p50_ms"] is None and snap["p95_ms"] is None and snap["p99_ms"] is None
    assert snap["by_outcome"] == {}


async def test_all_snapshots_has_each_provider_once(clock):
    snaps = await health.all_snapshots()
    assert sorted(snaps) == ["gemini", "nvidia_nim", "openai"]


async def test_record_swallows_redis_errors(monkeypatch, caplog):
    from redis.exceptions import ConnectionError as RedisConnectionError

    class Broken:
        def pipeline(self, *a, **kw):
            raise RedisConnectionError("down")

    monkeypatch.setattr(health, "r", Broken())
    await health.record("openai", "success", 1)  # must not raise
    assert "health.record failed" in caplog.text
