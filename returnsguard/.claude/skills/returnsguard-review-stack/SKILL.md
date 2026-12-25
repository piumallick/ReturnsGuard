---
name: returnsguard-review-stack
description: Use to start, restart, check or stop an isolated second ReturnsGuard stack (own database, Redis db, ports and .run/review/ files) for evals or review work, without disturbing the user's own services on ports 8000/8100/8501.
---

# Isolated review stack

The user usually has their own stack running from `scripts/run_local.sh` (API 8000, mocks 8100, UI 8501, files in `.run/*.pid` and `.run/*.log`). Starting a second stack the same way overwrites their pid files and truncates their logs. This happened once. The isolated stack avoids it:

| | user's stack | isolated stack |
|---|---|---|
| database | returnguard | returnguard_review |
| Redis | db 0 | db 5 |
| API / mocks / UI | 8000 / 8100 / 8501 | 8001 / 8101 / 8502 |
| pid and log files | `.run/` | `.run/review/` |

## Use
```bash
.claude/skills/returnsguard-review-stack/stack.sh start     # create the database if needed, start 6 processes
.claude/skills/returnsguard-review-stack/stack.sh status
.claude/skills/returnsguard-review-stack/stack.sh restart   # after changing code or prompts
.claude/skills/returnsguard-review-stack/stack.sh stop
```
Run it from the repo root. Postgres and Redis must already be running. The script stops only the processes listed in `.run/review/*.pid`, which it started.

## Rules
- Never kill by name (`pkill python`, `pkill streamlit`) and never touch `.run/*.pid` outside `.run/review/`. The user's PIDs are theirs.
- If a service looks dead, read `.run/review/<name>.log` before restarting.
- Use `LLM_MODE=fake` for a quick check; the script defaults to `live`. Override with `LLM_MODE=fake .../stack.sh start`.
- The project `.venv` may be broken (Streamlit static files missing). Set `RG_PY=/path/to/python` to use another interpreter; the default is `.venv/bin/python`.
- Review UI: http://localhost:8502, API docs: http://localhost:8001/docs. Dev keys are `INTAKE_API_KEY` (default `dev-intake-key`) and `REVIEWER_API_KEY` in `.env`.
- Real claims submitted here (for example `POST /claims` with RC00541) change the mock payment service's memory and can distort later eval copies of the same order. Say so when you submit one.
