.PHONY: setup up down test integration smoke lint format migrate secrets check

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
	uv run --locked python -m tests.guard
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
	uv run --locked alembic upgrade head

secrets:
	gitleaks git --staged --redact .
	gitleaks dir --redact --no-banner app
	gitleaks dir --redact --no-banner tests

check: lint test secrets
