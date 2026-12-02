"""compute_backoff: full jitter within [0, min(cap, base * 2^attempt)]."""

import pytest

from gateway.config import BACKOFF_BASE_S, BACKOFF_CAP_S, JOB_MAX_ATTEMPTS
from gateway.jobs import compute_backoff


@pytest.mark.parametrize("attempt", list(range(0, JOB_MAX_ATTEMPTS + 1)) + [20, 50])
def test_backoff_stays_in_window(attempt):
    ceiling = min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2**attempt)
    samples = [compute_backoff(attempt) for _ in range(1000)]
    assert all(0 <= d <= ceiling for d in samples)
    assert max(samples) <= BACKOFF_CAP_S
    # Full jitter spreads over the whole window, not just near the top.
    assert min(samples) < ceiling * 0.1
    assert max(samples) > ceiling * 0.9


def test_cap_reached_from_attempt_8():
    assert BACKOFF_BASE_S * 2**7 < BACKOFF_CAP_S <= BACKOFF_BASE_S * 2**8
