"""Static gateway configuration: deployments, request classes, breaker thresholds, tenants.

Clients never name a real model. They send `model: "fast" | "smart" | "bulk"`, and
each request class maps to its own ordered list of provider deployments, timeout
and hedging policy. This plays the same role as `model_list` plus `order` in
LiteLLM's Router, but the gateway owns the failover logic itself (half-open
probing, per-class preference lists, hedging).
"""

import os
from dataclasses import dataclass
from typing import Literal

from dotenv import load_dotenv

# override=False: variables already set (e.g. by docker-compose) win over .env.
load_dotenv(override=False)

Provider = Literal["nvidia_nim", "openai", "gemini"]
PROVIDERS: tuple[Provider, ...] = ("nvidia_nim", "openai", "gemini")


def _env(name: str, default: str) -> str:
    """Like os.getenv, but treats an empty value (KEY=) as unset."""
    return os.getenv(name) or default


# --- Deployments -----------------------------------------------------------


@dataclass(frozen=True)
class Deployment:
    provider: Provider
    model: str  # LiteLLM model string, e.g. "openai/gpt-4o-mini"
    api_base: str | None = None


def _deployment(provider: Provider, model_name: str) -> Deployment:
    return Deployment(
        provider=provider,
        model=f"{provider}/{model_name}",
        api_base=os.getenv(f"{provider.upper()}_API_BASE") or None,
    )


FAST_DEPLOYMENTS: dict[Provider, Deployment] = {
    "nvidia_nim": _deployment("nvidia_nim", _env("NVIDIA_NIM_FAST_MODEL", "nvidia/nemotron-3.5-bolt-e4b")),
    "openai": _deployment("openai", _env("OPENAI_FAST_MODEL", "gpt-4o-mini")),
    "gemini": _deployment("gemini", _env("GEMINI_FAST_MODEL", "gemini-3.5-flash-lite")),
}

SMART_DEPLOYMENTS: dict[Provider, Deployment] = {
    "nvidia_nim": _deployment("nvidia_nim", _env("NVIDIA_NIM_SMART_MODEL", "nvidia/nemotron-3-ultra-550b-a55b")),
    "openai": _deployment("openai", _env("OPENAI_SMART_MODEL", "gpt-6.2-sol")),
    "gemini": _deployment("gemini", _env("GEMINI_SMART_MODEL", "gemini-3.6-flash")),
}


# --- Request classes -------------------------------------------------------

ClassName = Literal["fast", "smart", "bulk"]


@dataclass(frozen=True)
class RequestClass:
    name: ClassName
    deployments: tuple[Deployment, ...]  # ordered preference list, tried first to last
    timeout_s: float
    hedge_after_ms: int | None = None  # start a backup call after this long; None = no hedging


REQUEST_CLASSES: dict[ClassName, RequestClass] = {
    # Short classification / routing calls: low latency matters most, so hedge early.
    "fast": RequestClass(
        name="fast",
        deployments=(
            FAST_DEPLOYMENTS["nvidia_nim"],
            FAST_DEPLOYMENTS["openai"],
            FAST_DEPLOYMENTS["gemini"],
        ),
        timeout_s=10.0,
        hedge_after_ms=1500,
    ),
    # Long generations: quality first, generous timeout, never pay twice via hedging.
    "smart": RequestClass(
        name="smart",
        deployments=(
            SMART_DEPLOYMENTS["nvidia_nim"],
            SMART_DEPLOYMENTS["openai"],
            SMART_DEPLOYMENTS["gemini"],
        ),
        timeout_s=90.0,
    ),
    # Deferrable jobs: latency barely matters.
    "bulk": RequestClass(
        name="bulk",
        deployments=(
            FAST_DEPLOYMENTS["gemini"],
            FAST_DEPLOYMENTS["openai"],
            FAST_DEPLOYMENTS["nvidia_nim"],
        ),
        timeout_s=120.0,
    ),
}


# --- Circuit breaker thresholds --------------------------------------------


@dataclass(frozen=True)
class BreakerThresholds:
    window_s: int = 60  # sliding window for error rate and latency
    min_requests: int = 10  # don't judge a provider on fewer calls than this
    error_rate: float = 0.5  # open when errors / calls >= this
    p95_budget_s: float = 8.0  # open when p95 latency exceeds this
    cooldown_s: int = 30  # open -> half-open after this long
    probe_fraction: float = 0.1  # share of traffic sent as probes while half-open
    probes_to_close: int = 3  # consecutive probe successes needed to close


THRESHOLDS = BreakerThresholds()

# Flat names used by gateway.health and gateway.breaker.
WINDOW_S: int = THRESHOLDS.window_s  # sliding window for per-provider health stats
MIN_REQUESTS: int = THRESHOLDS.min_requests
ERROR_RATE_THRESHOLD: float = THRESHOLDS.error_rate
P95_BUDGET_MS: float = THRESHOLDS.p95_budget_s * 1000
COOLDOWN_S: int = THRESHOLDS.cooldown_s
PROBE_RATIO: float = THRESHOLDS.probe_fraction
PROBES_TO_CLOSE: int = THRESHOLDS.probes_to_close


# --- Deferrable jobs (gateway.worker) --------------------------------------

WORKER_CONCURRENCY: int = 8  # jobs run at once per worker process
WORKER_POLL_S: float = 0.5  # how often the worker checks gw:queue
WORKER_BATCH: int = 20  # max jobs fetched per poll
JOB_MAX_ATTEMPTS: int = 8  # failed attempts before a job is dead
BACKOFF_BASE_S: float = 2  # retry delay = random(0, min(cap, base * 2^attempt))
BACKOFF_CAP_S: float = 300


# --- Tenants ---------------------------------------------------------------


def parse_gateway_keys(raw: str) -> dict[str, str]:
    """Parse "tenant:key,tenant:key" into {key: tenant}.

    Entries with an empty key (as in .env.example) are skipped.
    """
    keys: dict[str, str] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        tenant, sep, key = entry.partition(":")
        tenant, key = tenant.strip(), key.strip()
        if not sep or not tenant:
            raise ValueError(f"GATEWAY_KEYS entry must be tenant:key, got {entry!r}")
        if not key:
            continue
        if key in keys:
            raise ValueError(f"GATEWAY_KEYS has a duplicate key for tenants {keys[key]!r} and {tenant!r}")
        keys[key] = tenant
    return keys


API_KEYS: dict[str, str] = parse_gateway_keys(os.getenv("GATEWAY_KEYS", ""))

ADMIN_KEY: str = os.getenv("ADMIN_KEY", "")
FAILOVER_ENABLED: bool = os.getenv("FAILOVER_ENABLED", "true").strip().lower() in ("1", "true", "yes")
