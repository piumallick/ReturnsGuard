#!/usr/bin/env bash
# Isolated ReturnsGuard stack: own database, Redis db, ports and pid/log files. Never touches .run/*.pid.
#   stack.sh start | stop | restart | status
set -euo pipefail
cd "$(dirname "$0")/../../.."
RUN=.run/review
mkdir -p "$RUN"
PY=${RG_PY:-.venv/bin/python}
DB=returnguard_review
[[ -f .env ]] && { set -a; . ./.env; set +a; }
export DATABASE_URL=postgresql://returnguard:returnguard@localhost:5432/$DB
export REDIS_URL=redis://localhost:6379/5
export MOCKS_BASE_URL=http://localhost:8101
export SHADOW_MODE=${SHADOW_MODE:-false}
export LLM_MODE=${LLM_MODE:-live}
export POLICY_VERSION=${POLICY_VERSION:-v4.1}
export PYTHONPATH=src

alive() { [[ -f $RUN/$1.pid ]] && kill -0 "$(cat "$RUN/$1.pid")" 2>/dev/null; }

start_one() {  # name, write-key, command...
  local name=$1 wkey=$2; shift 2
  if alive "$name"; then echo "  $name already running"; return; fi
  EXTERNAL_WRITE_KEY="$wkey" nohup "$@" >"$RUN/$name.log" 2>&1 &
  echo $! >"$RUN/$name.pid"
  echo "  $name started (pid $!)"
}

stop_all() {
  for f in "$RUN"/*.pid; do
    [[ -e $f ]] || continue
    n=$(basename "$f" .pid)
    if kill -0 "$(cat "$f")" 2>/dev/null; then kill "$(cat "$f")" && echo "  stopped $n"; fi
    rm -f "$f"
  done
}

case "${1:-}" in
  start)
    pg_isready -q || { echo "Postgres is not running"; exit 1; }
    redis-cli ping >/dev/null 2>&1 || { echo "Redis is not running"; exit 1; }
    if ! psql -d postgres -Atc "select 1 from pg_database where datname='$DB'" | grep -q 1; then
      createdb -O returnguard "$DB"
      psql -q -d "$DB" -c "CREATE EXTENSION IF NOT EXISTS vector"
    fi
    PGPASSWORD=returnguard psql -q -v ON_ERROR_STOP=1 -h localhost -U returnguard -d "$DB" \
      -c "SET client_min_messages = warning" -f db/schema.sql
    WKEY=${EXTERNAL_WRITE_KEY:-dev-write-key}
    echo "Starting isolated stack (LLM_MODE=$LLM_MODE, POLICY_VERSION=$POLICY_VERSION)"
    start_one mocks     ""      "$PY" -m uvicorn returnguard.mocks.app:app --port 8101
    start_one api       ""      "$PY" -m uvicorn returnguard.api.main:app --port 8001
    start_one worker1   ""      "$PY" -m arq returnguard.worker.WorkerSettings
    start_one relay     "$WKEY" "$PY" -m returnguard.execution.relay
    start_one scheduler ""      "$PY" -m returnguard.scheduler
    start_one review-ui ""      "$PY" -m streamlit run src/returnguard/review_ui/app.py --server.port 8502 --server.headless true
    echo "API http://localhost:8001/docs   UI http://localhost:8502   Mocks http://localhost:8101/docs"
    ;;
  stop) stop_all ;;
  restart) stop_all; sleep 2; exec "$0" start ;;
  status)
    for f in "$RUN"/*.pid; do
      [[ -e $f ]] || continue
      n=$(basename "$f" .pid)
      alive "$n" && echo "  $n running" || echo "  $n STOPPED (see $RUN/$n.log)"
    done
    ;;
  *) sed -n 2,3p "$0"; exit 1 ;;
esac
