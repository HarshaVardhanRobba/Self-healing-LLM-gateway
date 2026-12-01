"""Outcome taxonomy shared by providers, router and health.

Kept in its own module so gateway.health can import it without pulling in
gateway.providers (which imports gateway.hooks, which imports gateway.health).
"""

OUTCOMES = (
    "success",
    "rate_limit",
    "timeout",
    "server_error",
    "connection",
    "auth",
    "content_filter",
    "context_window",
    "bad_request",
)

# Failures that are the provider's fault and count against its health.
COUNTED_FAILURES = frozenset({"rate_limit", "timeout", "server_error", "connection", "auth"})

# Failures worth retrying on the next provider. content_filter doesn't hurt
# health (the provider worked as designed) but another provider may accept it.
FAILOVER_ON = COUNTED_FAILURES | {"content_filter"}
