#!/usr/bin/env bash
# Run the whole stack without Docker, using Homebrew Postgres 16 (+ pgvector) and Redis.
#
#   scripts/run_local.sh start [--reset]   start everything (--reset wipes and recreates the database)
#   scripts/run_local.sh stop              stop the app processes (Postgres and Redis keep running)
#   scripts/run_local.sh status            show what is running
#
# Logs go to .run/<service>.log. Like docker-compose.yml, only the relay gets EXTERNAL_WRITE_KEY.
set -euo pipefail
cd "$(dirname "$0")/.."
RUN=.run
mkdir -p "$RUN"
PY=.venv/bin/python

load_env() { set -a; . ./.env; set +a; }

start_one() {  # name, write-key, command...
  local name=$1 wkey=$2; shift 2
  if [[ -f $RUN/$name.pid ]] && kill -0 "$(cat $RUN/$name.pid)" 2>/dev/null; then
    echo "  $name already running"; return
  fi
  EXTERNAL_WRITE_KEY="$wkey" nohup "$@" >"$RUN/$name.log" 2>&1 &
  echo $! >"$RUN/$name.pid"
  echo "  $name started (pid $!, log $RUN/$name.log)"
}

reset_db() {
  echo "Resetting database returnguard"
  dropdb --if-exists returnguard
  createdb -O returnguard returnguard
  psql -q -d returnguard -c "CREATE EXTENSION IF NOT EXISTS vector"
  PGPASSWORD=returnguard psql -q -v ON_ERROR_STOP=1 -h localhost -U returnguard -d returnguard -f db/schema.sql
  redis-cli FLUSHDB >/dev/null
}

case "${1:-}" in
  start)
    load_env
    pg_isready -q || brew services start postgresql@16 >/dev/null || true
    redis-cli ping >/dev/null 2>&1 || brew services start redis >/dev/null || true
    for _ in $(seq 20); do pg_isready -q && break; sleep 1; done
    psql -d postgres -Atc "select 1 from pg_roles where rolname='returnguard'" | grep -q 1 \
      || psql -d postgres -c "CREATE ROLE returnguard LOGIN PASSWORD 'returnguard'"
    psql -d postgres -Atc "select 1 from pg_database where datname='returnguard'" | grep -q 1 || reset_db
    [[ "${2:-}" == "--reset" ]] && reset_db
    # The schema is idempotent (IF NOT EXISTS throughout), so new tables reach an existing database too.
    PGPASSWORD=returnguard psql -q -v ON_ERROR_STOP=1 -h localhost -U returnguard -d returnguard \
      -c "SET client_min_messages = warning" -f db/schema.sql
    WKEY=${EXTERNAL_WRITE_KEY:-dev-write-key}
    export PYTHONPATH=src
    echo "Starting services"
    start_one mocks     ""      $PY -m uvicorn returnguard.mocks.app:app --port 8100
    start_one api       ""      $PY -m uvicorn returnguard.api.main:app --port 8000
    start_one worker1   ""      $PY -m arq returnguard.worker.WorkerSettings
    start_one worker2   ""      $PY -m arq returnguard.worker.WorkerSettings
    start_one relay     "$WKEY" $PY -m returnguard.execution.relay
    start_one scheduler ""      $PY -m returnguard.scheduler
    start_one review-ui ""      $PY -m streamlit run src/returnguard/review_ui/app.py --server.port 8501 --server.headless true
    echo "API docs  http://localhost:8000/docs"
    echo "Review UI http://localhost:8501"
    echo "Mocks     http://localhost:8100/docs"
    ;;
  stop)
    for f in "$RUN"/*.pid; do
      [[ -e $f ]] || continue
      kill "$(cat "$f")" 2>/dev/null && echo "  stopped $(basename "$f" .pid)" || true
      rm -f "$f"
    done
    ;;
  status)
    for f in "$RUN"/*.pid; do
      [[ -e $f ]] || continue
      n=$(basename "$f" .pid)
      kill -0 "$(cat "$f")" 2>/dev/null && echo "  $n running" || echo "  $n STOPPED (see $RUN/$n.log)"
    done
    ;;
  *) sed -n 2,8p "$0"; exit 1 ;;
esac
