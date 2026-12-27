# Requires uv (https://docs.astral.sh/uv/) and GNU Make (Windows: "winget install ezwinports.make" or
# "choco install make"). When uv came from pip and is not on the PATH: make install UV="python -m uv".
UV := uv

.PHONY: help install run lint format typecheck test check audit lock upgrade

help:
	@echo "make install     Create .venv and install exactly what uv.lock holds"
	@echo "make run         Run the worker (reads .env)"
	@echo "make lint        ruff check"
	@echo "make format      ruff format"
	@echo "make typecheck   mypy (strict)"
	@echo "make test        pytest"
	@echo "make check       lint + typecheck + test"
	@echo "make audit       Known vulnerabilities in the locked packages"
	@echo "make lock        Update uv.lock after editing pyproject.toml"
	@echo "make upgrade     Bring every package to its newest accepted version"

install:
	$(UV) sync --locked

run:
	$(UV) run python -m app.main

lint:
	$(UV) run ruff check app/ tests/ scripts/
	$(UV) run ruff format --check app/ tests/ scripts/

format:
	$(UV) run ruff format app/ tests/

typecheck:
	$(UV) run mypy app/ tests/ scripts/

test:
	$(UV) run pytest -q

check: lint typecheck test

audit:
	$(UV) audit --locked

lock:
	$(UV) lock

upgrade:
	$(UV) lock --upgrade
