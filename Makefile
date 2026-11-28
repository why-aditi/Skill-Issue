.PHONY: setup install db data load smoke test lint api web e2e

install:
	uv sync
	cd web && pnpm install

db:  ## create DB + run migrations
	createdb skill_issue 2>/dev/null || true
	uv run alembic upgrade head

data:  ## RBA sample (or synthetic fallback) + synthetic layers + campaigns -> data/out/events.jsonl
	uv run python -m data.sample_rba
	uv run python -m data.synthesize

load: db  ## load data/out into Postgres
	uv run python -m data.load

smoke:  ## Keshav's half of the Phase 0 smoke: Postgres connect + API health
	uv run python -c "from sqlalchemy import text; from api.db import engine; engine.connect().execute(text('select 1')); print('postgres ok')"
	uv run python -c "from fastapi.testclient import TestClient; from api.main import app; print(TestClient(app).get('/health').json())"

test:
	uv run pytest -q

lint:
	uv run ruff check .
	uv run mypy agents meko llm bench api data sim

api:
	uv run uvicorn api.main:app --reload --port 8000

web:
	cd web && pnpm dev

e2e:
	cd web && pnpm exec playwright test

setup: install data load  ## one command: deps, dataset sample + synthesis, DB migrate + load
	@echo "Ready. Run 'make api' and 'make web' in two terminals, then open http://localhost:3000"
