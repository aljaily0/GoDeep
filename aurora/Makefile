.PHONY: install test lint preflight run
install:
	python -m pip install -e ".[dev]"
test:
	python -m pytest -q
lint:
	ruff check aurora tests
preflight:
	python scripts/preflight.py
run:
	uvicorn aurora.api:app --reload
