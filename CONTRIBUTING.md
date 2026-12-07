# Contributing

Thanks for taking a look. Issues and pull requests are welcome.

## Development setup

```bash
# Linux and macOS
python3.13 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pytest -q
```

```powershell
# Windows (PowerShell)
python -m venv .venv; .venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m pytest -q
```

The test suite runs offline: providers are faked and Redis is fakeredis. No keys or Docker are needed. To run the
full stack, see [docs/SETUP.md](docs/SETUP.md).

## Before you open a pull request

- `pytest -q` passes.
- New behaviour has a test. Failover rules, breaker transitions and idempotency are the parts most worth testing.
- Provider calls go through `gateway/providers.py`; clients keep naming request classes, never models.
- Thresholds, timeouts and provider order live in `gateway/config.py`.
- Prometheus labels stay low-cardinality: never a request id or run id.
- No secrets in commits. `.env` is gitignored; add new settings to `.env.example` and to the configuration table in
  [docs/SETUP.md](docs/SETUP.md).
- If a change moves a measured number, measure it again and update [docs/RESULTS.md](docs/RESULTS.md). Do not
  estimate.

## Reporting a bug

Open an issue with the request class, the `X-Request-Id`, the response body, and the matching lines from
`docker compose logs gateway`. The output of `GET /health/providers` helps. Remove keys and anything private first.
