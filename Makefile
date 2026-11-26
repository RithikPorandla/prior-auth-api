.PHONY: up down migrate seed tokens test lint openapi

up:
	docker compose up -d --build

down:
	docker compose down

migrate:
	uv run alembic upgrade head

seed:
	uv run python -m app.db.seed

tokens:
	uv run python scripts/mint_token.py --all

test:
	uv run pytest

lint:
	uv run ruff check .
	uv run mypy app

openapi:
	uv run python scripts/export_openapi.py
