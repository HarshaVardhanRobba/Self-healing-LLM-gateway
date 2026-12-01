"""Outcome labels for every exception type, including LiteLLM's subclass traps."""

import asyncio

import httpx
import litellm
import openai
import pytest

from gateway.providers import COUNTED_FAILURES, FAILOVER_ON, OUTCOMES, ProviderError, classify

M, P = "openai/gpt-4o-mini", "openai"
REQ = httpx.Request("POST", "https://api.example.com/v1/chat/completions")


def resp(status: int) -> httpx.Response:
    return httpx.Response(status, request=REQ)


def test_asyncio_timeout():
    assert classify(asyncio.TimeoutError()) == "timeout"


def test_litellm_timeout_is_timeout_not_connection():
    exc = litellm.Timeout(message="t", model=M, llm_provider=P)
    assert isinstance(exc, openai.APIConnectionError)  # the trap: a connection error in openai's hierarchy
    assert classify(exc) == "timeout"


def test_rate_limit():
    assert classify(litellm.RateLimitError(message="r", llm_provider=P, model=M, response=resp(429))) == "rate_limit"


def test_content_policy_is_content_filter_not_bad_request():
    exc = litellm.ContentPolicyViolationError(message="c", model=M, llm_provider=P, response=resp(400))
    assert isinstance(exc, litellm.BadRequestError)  # the trap
    assert classify(exc) == "content_filter"


def test_context_window_is_context_window_not_bad_request():
    exc = litellm.ContextWindowExceededError(message="w", model=M, llm_provider=P, response=resp(400))
    assert isinstance(exc, litellm.BadRequestError)  # the trap
    assert classify(exc) == "context_window"


def test_auth():
    assert classify(litellm.AuthenticationError(message="a", llm_provider=P, model=M, response=resp(401))) == "auth"


def test_bad_request():
    assert classify(litellm.BadRequestError(message="b", model=M, llm_provider=P, response=resp(400))) == "bad_request"


def test_connection():
    assert classify(litellm.APIConnectionError(message="n", llm_provider=P, model=M, request=REQ)) == "connection"


@pytest.mark.parametrize(
    "exc",
    [
        litellm.ServiceUnavailableError(message="s", llm_provider=P, model=M, response=resp(503)),
        litellm.InternalServerError(message="i", llm_provider=P, model=M, response=resp(500)),
        litellm.APIError(status_code=500, message="e", llm_provider=P, model=M, request=REQ),
        RuntimeError("unknown"),
    ],
    ids=["service_unavailable", "internal_server", "api_error", "unknown"],
)
def test_everything_else_is_server_error(exc):
    assert classify(exc) == "server_error"


def test_outcome_attribute_wins():
    assert classify(ProviderError("gemini", "rate_limit")) == "rate_limit"


def test_taxonomy_sets():
    assert COUNTED_FAILURES <= set(OUTCOMES)
    assert FAILOVER_ON == COUNTED_FAILURES | {"content_filter"}
    assert not {"bad_request", "context_window", "success"} & FAILOVER_ON
