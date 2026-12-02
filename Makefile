# Self-Healing LLM Gateway: common tasks. Recipes use a POSIX shell (Git Bash on Windows).

# Local venv Python (Windows or Unix layout).
PY := $(if $(wildcard .venv/Scripts/python.exe),.venv/Scripts/python,.venv/bin/python)
GATEWAY ?= http://localhost:8000
PROVIDER ?= groq
# Reads ADMIN_KEY from .env at run time (not via `include`, so special characters are safe).
ADMIN_KEY_CMD = grep '^ADMIN_KEY=' .env | cut -d= -f2- | tr -d '\r'

.PHONY: help up down logs ps test smoke check chaos-break chaos-clear loadtest reset

help:
	@echo "make up            build and start the whole stack (detached)"
	@echo "make check         check every service (scripts/check_stack.sh)"
	@echo "make down          stop the stack (keeps data)"
	@echo "make logs          follow logs of all services"
	@echo "make ps            list services and health"
	@echo "make test          run the test suite in the local venv"
	@echo "make smoke         smoke test against the running gateway"
	@echo "make chaos-break   force PROVIDER=$(PROVIDER) to fail (needs step 3D chaos endpoints)"
	@echo "make chaos-clear   stop all injected faults"
	@echo "make loadtest      steady traffic for the benchmark (needs scripts/loadgen.py)"
	@echo "make reset         stop and DELETE all data volumes"

up:
	@docker network inspect llm-net >/dev/null 2>&1 || docker network create llm-net
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f --tail=100

ps:
	docker compose ps

test:
	$(PY) -m pytest -q

smoke:
	$(PY) scripts/smoke_test.py

check:
	bash scripts/check_stack.sh

chaos-break:
	@key=$$($(ADMIN_KEY_CMD)); \
	curl -fsS -X POST -H "X-Admin-Key: $$key" -H "Content-Type: application/json" \
	  -d '{"error_rate": 1.0}' $(GATEWAY)/admin/chaos/$(PROVIDER) \
	  || { echo "chaos endpoint not available yet (step 3D)"; exit 1; }

chaos-clear:
	@key=$$($(ADMIN_KEY_CMD)); \
	curl -fsS -X DELETE -H "X-Admin-Key: $$key" $(GATEWAY)/admin/chaos \
	  || { echo "chaos endpoint not available yet (step 3D)"; exit 1; }

loadtest:
	@test -f scripts/loadgen.py || { echo "scripts/loadgen.py not written yet"; exit 1; }
	$(PY) scripts/loadgen.py --rps 5 --seconds 600

reset:
	@echo "WARNING: this stops the stack and DELETES all volumes: Redis (breakers, jobs, usage),"
	@echo "Prometheus history and Grafana settings. It cannot be undone."
	@printf "Type 'yes' to continue: "; read ans; [ "$$ans" = "yes" ] || { echo "aborted"; exit 1; }
	docker compose down -v
