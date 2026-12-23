.PHONY: setup demo up down logs data test lint eval eval-chaos replay-webhooks

setup:            ## local virtualenv for tests and linting
	python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev,ui,mcp]"

data:             ## regenerate the synthetic dataset (deterministic)
	python scripts/generate_data.py --out data --seed 42

up:
	@test -f .env || cp .env.example .env
	docker compose up -d --build

demo: up          ## full stack + 25 sample claims
	@echo "Waiting for the API..." && sleep 8
	python scripts/submit_sample_claims.py --n 25
	@echo "API      http://localhost:8000/docs"
	@echo "Review   http://localhost:8501"
	@echo "Traces   https://smith.langchain.com (project: $$LANGSMITH_PROJECT, if LANGSMITH_TRACING=true)"

down:
	docker compose down -v

logs:
	docker compose logs -f api worker relay

replay-webhooks:  ## post WMS receipt events (with planted duplicates) to the API
	python scripts/replay_wms_events.py

test:
	pytest -q

lint:
	ruff check src tests evals scripts

eval:             ## 400-case golden set against the running stack
	python -m evals.run --golden data/truth/golden.jsonl --out evals/scorecard.md

eval-chaos:
	FAULT_PROFILE=chaos docker compose up -d mocks && RETRY_BACKOFF_SCALE=0.05 python -m evals.run --golden data/truth/golden.jsonl --out evals/scorecard_chaos.md --fault chaos
