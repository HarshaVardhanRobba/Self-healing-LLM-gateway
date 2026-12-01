"""Smoke test against a running gateway on localhost:8000.

Usage: python scripts/smoke_test.py
"""

from pathlib import Path
from uuid import uuid4

import httpx
import openai
from dotenv import dotenv_values
from openai import OpenAI

BASE_URL = "http://localhost:8000/v1"
ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def loadtest_key() -> str:
    for entry in (dotenv_values(ENV_PATH).get("GATEWAY_KEYS") or "").split(","):
        tenant, _, key = entry.strip().partition(":")
        if tenant == "loadtest" and key:
            return key
    raise SystemExit("No loadtest key found in GATEWAY_KEYS in .env")


def rid() -> dict[str, str]:
    return {"X-Request-Id": str(uuid4())}


def check(name: str, fn, status: int, code: str | None = None) -> bool:
    try:
        fn()
    except openai.APIStatusError as exc:
        body = exc.body if isinstance(exc.body, dict) else {}
        got_code = body.get("code") or (body.get("error") or {}).get("code")
        ok = exc.status_code == status and (code is None or got_code == code)
        print(f"{'PASS' if ok else 'FAIL'}  {name}: got {exc.status_code} {got_code}")
        return ok
    print(f"FAIL  {name}: request succeeded, expected {status}")
    return False


def main() -> int:
    key = loadtest_key()
    client = OpenAI(base_url=BASE_URL, api_key=key, default_headers={"X-Feature": "smoke-test"}, max_retries=0)
    msgs = [{"role": "user", "content": "Reply with the single word ok."}]
    failures = 0

    for cls in ["fast", "smart", "bulk"]:
        try:
            raw = client.chat.completions.with_raw_response.create(
                model=cls, messages=msgs, max_tokens=10, extra_headers=rid()
            )
            reply = raw.parse().choices[0].message.content
            print(
                f"{cls:<6} reply={reply!r:<12} provider={raw.headers.get('X-Gateway-Provider'):<10}"
                f" cost_usd={raw.headers.get('X-Gateway-Cost-USD')}"
            )
        except openai.APIStatusError as exc:
            failures += 1
            print(f"{cls:<6} ERROR {exc.status_code}: {exc.message}")

    # Per-run usage: 3 calls tagged with one run id, then read the totals back.
    # The run's totals live in Redis for 7 days, so compare against the count before
    # this run: that keeps the check valid when the smoke test is run again.
    run_id = "smoke-run-1"

    def usage() -> dict:
        r = httpx.get(
            f"{BASE_URL}/usage/{run_id}",
            headers={"Authorization": f"Bearer {key}", "X-Feature": "smoke-test", **rid()},
        )
        return r.json() if r.status_code == 200 else {"calls": 0, "cost_usd": 0.0}

    before = usage()["calls"]
    for _ in range(3):
        try:
            client.chat.completions.create(
                model="fast", messages=msgs, max_tokens=10, extra_headers={**rid(), "X-Run-Id": run_id}
            )
        except openai.APIStatusError as exc:
            print(f"run call ERROR {exc.status_code}: {exc.message}")
    after = usage()
    ok = after["calls"] - before == 3
    failures += not ok
    print(f"{'PASS' if ok else 'FAIL'}  usage {run_id}: +{after['calls'] - before} calls "
          f"(total {after['calls']}, cost_usd={after['cost_usd']:.6f})")

    bad_key = OpenAI(base_url=BASE_URL, api_key="wrong-key", default_headers={"X-Feature": "smoke-test"}, max_retries=0)
    no_feature = OpenAI(base_url=BASE_URL, api_key=key, max_retries=0)

    results = [
        check("wrong API key -> 401",
              lambda: bad_key.chat.completions.create(model="fast", messages=msgs, extra_headers=rid()), 401),
        check("missing X-Feature -> 400",
              lambda: no_feature.chat.completions.create(model="fast", messages=msgs, extra_headers=rid()), 400),
        check("model=gpt-4o -> 400 unknown_request_class",
              lambda: client.chat.completions.create(model="gpt-4o", messages=msgs, extra_headers=rid()),
              400, "unknown_request_class"),
        check("stream=True -> 400",
              lambda: client.chat.completions.create(model="fast", messages=msgs, stream=True, extra_headers=rid()),
              400, "streaming_not_supported"),
    ]
    failures += results.count(False)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
