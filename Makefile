PYTHON ?= .venv/bin/python
EVAL_OUTPUT ?= data/evaluation/sales/capture.json

.PHONY: check lint format format-check test eval-sales

check: lint format-check test

lint:
	$(PYTHON) -m ruff check app scripts tests

format:
	$(PYTHON) -m ruff format app scripts tests

format-check:
	$(PYTHON) -m ruff format --check app scripts tests

test:
	$(PYTHON) -m pytest -q

eval-sales:
	$(PYTHON) scripts/evaluate_conversations.py --output "$(EVAL_OUTPUT)"
