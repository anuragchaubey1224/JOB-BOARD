# Job liveness system.
#
#   make install   create the venv and install the package
#   make up        start postgres + redis, wait until healthy
#   make test      unit tests (no database needed)
#   make config    print resolved configuration with provenance
#   make sim       recompute architecture.md 7.2 from that configuration
#
# `make up && make test` is the Part 0 acceptance check.

PY := .venv/bin/python
UV := $(shell command -v uv 2>/dev/null)

.DEFAULT_GOAL := help
.PHONY: help install up down test test-int lint fmt config sim migrate clean

help:
	@grep -E '^[a-z-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  %-12s %s\n", $$1, $$2}'

install: ## create .venv and install the package with dev extras
ifdef UV
	uv venv --python 3.11 .venv 2>/dev/null || true
	uv pip install --python $(PY) -e ".[dev]"
else
	python3 -m venv .venv
	$(PY) -m pip install -q --upgrade pip
	$(PY) -m pip install -e ".[dev]"
endif

up: ## start postgres + redis and wait until both are healthy
	docker compose up -d --wait

down: ## stop them, keep the volume
	docker compose down

test: ## unit tests — deliberately runnable with nothing running
	$(PY) -m pytest -m "not integration"

test-int: ## integration tests (needs `make up`)
	$(PY) -m pytest -m integration

lint: ## check style and import order
	$(PY) -m ruff check src tests
	$(PY) -m ruff format --check src tests

fmt: ## apply formatting
	$(PY) -m ruff format src tests
	$(PY) -m ruff check --fix src tests

config: ## print resolved configuration with the provenance of every number
	$(PY) -m liveness config

sim: ## recompute the scheduler's cost argument (architecture.md 7.2)
	$(PY) -m liveness sim

serve: ## run the API (needs `make up`)
	$(PY) -m uvicorn liveness.api.app:app --reload --port 8000

migrate: ## apply pending database migrations (needs `make up`)
	$(PY) -m liveness migrate

clean: ## remove build and test artefacts
	rm -rf .pytest_cache .ruff_cache dist build **/__pycache__
