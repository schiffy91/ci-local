PYTHON ?= python3
PYTEST ?= pytest
RUFF ?= ruff

.PHONY: help test lint format-check checks plan

help:
	@printf "Targets:\n"
	@printf "  make test          Run pytest suite\n"
	@printf "  make lint          Run ruff lint checks\n"
	@printf "  make format-check  Run ruff format check\n"
	@printf "  make checks        Run all flake checks (ci/checks.sh)\n"
	@printf "  make plan          Print ci-local plan for HEAD\n"

test:
	CI_LOCAL_DEVICES=none $(PYTEST) -q

lint:
	$(RUFF) check src tests ci-local.py

format-check:
	$(RUFF) format --check src tests ci-local.py

checks:
	./ci/checks.sh

plan:
	$(PYTHON) -P ci-local.py plan
