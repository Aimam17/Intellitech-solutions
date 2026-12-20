.PHONY: install test test-pg lint demo up down migrate

install:
	pip install -e ".[dev,postgres,claude,validate]"

lint:
	ruff check ebookflow tests

test:
	pytest -q

test-pg:  ## needs EBOOKFLOW_TEST_DATABASE_URL=postgresql+psycopg://...
	pytest -q

demo:
	EBOOKFLOW_DATABASE_URL=sqlite:///./data/demo.db python -m ebookflow.demo

up:
	cp -n .env.example .env || true
	docker compose up -d --build

down:
	docker compose down

migrate:
	ebookflow-migrate upgrade
