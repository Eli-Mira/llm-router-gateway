PYTHON := .venv/bin/python
PIP := .venv/bin/pip
export TMPDIR := $(CURDIR)/.tmp
export PIP_CACHE_DIR := $(CURDIR)/.pip-cache

.PHONY: install test lint run bench seed docker

install:
	mkdir -p .tmp .pip-cache
	python3 -m venv .venv
	$(PIP) install -q -e ".[dev]"

test:
	$(PYTHON) -m pytest --cov=proxy --cov=routing --cov=guardrails --cov=accounting --cov-report=term-missing

lint:
	$(PYTHON) -m ruff check src tests scripts

run:
	$(PYTHON) -m uvicorn proxy.server:app --host 127.0.0.1 --port 8000

bench:
	$(PYTHON) scripts/load_test.py

seed:
	$(PYTHON) scripts/seed_key.py

docker:
	docker build -t llm-router-gateway .
