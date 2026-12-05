# Self-Healing LLM Gateway: common tasks. Recipes use a POSIX shell (Git Bash on Windows).

# Local venv Python (Windows or Unix layout).
PY := $(if $(wildcard .venv/Scripts/python.exe),.venv/Scripts/python,.venv/bin/python)
GATEWAY ?= http://localhost:8000
PROVIDER ?= nvidia_nim

.PHONY: help up down logs ps test smoke check chaos-break chaos-clear loadtest bench bench-all bench-report reset

help:
	@echo "make up            build and start the whole stack (detached)"
	@echo "make check         check every service (scripts/check_stack.sh)"
	@echo "make down          stop the stack (keeps data)"
	@echo "make logs          follow logs of all services"
	@echo "make ps            list services and health"
	@echo "make test          run the test suite in the local venv"
	@echo "make smoke         smoke test against the running gateway"
	@echo "make chaos-break   100% server_error on PROVIDER=$(PROVIDER) (see scripts/chaos.sh for more)"
	@echo "make chaos-clear   stop all injected faults"
	@echo "make loadtest      5 req/s for 10 minutes, prints availability and p95"
	@echo "make bench         one outage run (VARIANT=errors|latency FAILOVER=true|false)"
	@echo "make bench-all     all four runs (~45 min), then fill the README table"
	@echo "make bench-report  recompute numbers and the README table from bench/"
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
	bash scripts/chaos.sh break $(PROVIDER)

chaos-clear:
	bash scripts/chaos.sh clear all

loadtest:
	$(PY) scripts/loadgen.py --rps 5 --seconds 600

# One benchmark run: VARIANT=errors|latency, FAILOVER=true|false (see scripts/chaos_demo.sh).
VARIANT ?= errors
FAILOVER ?= true
RPS ?= 5
bench:
	bash scripts/chaos_demo.sh --variant $(VARIANT) --failover $(FAILOVER) --provider $(PROVIDER) --rps $(RPS)

# All four runs (about 45 minutes), then fill the README table.
bench-all:
	bash scripts/chaos_demo.sh --variant errors --failover false --provider $(PROVIDER) --rps $(RPS)
	bash scripts/chaos_demo.sh --variant errors --failover true --provider $(PROVIDER) --rps $(RPS)
	bash scripts/chaos_demo.sh --variant latency --failover false --provider $(PROVIDER) --rps $(RPS)
	bash scripts/chaos_demo.sh --variant latency --failover true --provider $(PROVIDER) --rps $(RPS)
	$(PY) scripts/bench_report.py bench/*/ --update-readme --rps $(RPS)

bench-report:
	$(PY) scripts/bench_report.py bench/*/ --update-readme --rps $(RPS)

reset:
	@echo "WARNING: this stops the stack and DELETES all volumes: Redis (breakers, jobs, usage),"
	@echo "Prometheus history and Grafana settings. It cannot be undone."
	@printf "Type 'yes' to continue: "; read ans; [ "$$ans" = "yes" ] || { echo "aborted"; exit 1; }
	docker compose down -v
