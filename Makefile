.PHONY: setup up down test integration smoke lint format migrate migration-current secrets check dev-api dev-worker

setup:
	uv sync --locked
	@umask 077; for f in .env .env.migrate .env.test; do \
		if [ ! -e "$$f" ]; then cp "$$f.example" "$$f"; fi; \
	done

up:
	docker compose up --build -d --wait

down:
	docker compose down

test:
	uv run --locked pytest -q tests/unit

integration:
	uv run --locked python -m tests.guard_test_entry
	uv run --locked pytest -q tests/integration

smoke:
	uv run --locked python -m app.workers.smoke

lint:
	uv run --locked ruff check .
	uv run --locked ruff format --check .

format:
	uv run --locked ruff check --fix .
	uv run --locked ruff format .

migrate:
	@if [ "$${MIGRATION_TARGET:-}" != "production" ] || [ -z "$${MIGRATION_CONFIRM_HOST:-}" ]; then \
		echo 'Usage: MIGRATION_TARGET=production MIGRATION_CONFIRM_HOST=<database-host> make migrate'; \
		exit 2; \
	fi
	uv run --locked alembic upgrade head

migration-current:
	@if [ "$${MIGRATION_TARGET:-}" != "production" ]; then \
		echo 'Usage: MIGRATION_TARGET=production make migration-current'; \
		exit 2; \
	fi
	uv run --locked alembic current

secrets:
	gitleaks git --staged --redact .
	gitleaks dir --redact --no-banner app
	gitleaks dir --redact --no-banner tests

check: lint test secrets

# Local-only API and worker launchers; scripts/run_dev.py validates targets first.
dev-api:
	uv run --locked python scripts/run_dev.py api

dev-worker:
	uv run --locked python scripts/run_dev.py worker
