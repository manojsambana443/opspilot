.PHONY: install test lint eval up down demo

install:
	pip install -r requirements-dev.txt

test:
	pytest -q

lint:
	ruff check src tests evals

eval:
	python evals/run_eval.py --rules-only --min-category 0.9 --min-action 0.9 --min-runbook 0.9

up:
	cp -n .env.example .env || true
	docker compose up --build -d

down:
	docker compose down -v

demo:
	python scripts/demo.py
