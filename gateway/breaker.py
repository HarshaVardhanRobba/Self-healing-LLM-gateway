"""Per-provider circuit breaker.

# Real closed/open/half-open breaker comes in step 3A
"""


class CircuitBreaker:
    def __init__(self, provider: str) -> None:
        self.provider = provider

    async def allow(self) -> bool:
        return True


_breakers: dict[str, CircuitBreaker] = {}


def get_breaker(provider: str) -> CircuitBreaker:
    """Return the one cached breaker for this provider."""
    if provider not in _breakers:
        _breakers[provider] = CircuitBreaker(provider)
    return _breakers[provider]
