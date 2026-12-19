# Heatwave Alert Router — Marine Parade Pilot MVP

Predicts block-level heat stress (WBGT) 2–6 hours ahead in Marine Parade, Singapore, sends multilingual check-ins on **Telegram** with a sheltered route to the nearest open cooling place, and escalates non-replies to caregivers → the 3 nearest vetted volunteers → the Community Club (CC) duty officer.

> **Emergency safety invariant:** Every alert, caregiver notice, and volunteer task includes *"If this is an emergency, call 995."* The system never replaces SCDF 995.

## Quick Start

```bash
# 1. Activate virtualenv (already created with Python 3.13)
source .venv/bin/activate

# 2. Compute static per-block heat offsets (local or inside Daytona sandbox)
python jobs/build_heat_offsets.py          # local
python jobs/build_heat_offsets.py --daytona

# 3. Run the deterministic heatwave replay (fake clock, zero paid API calls)
python jobs/replay_heatwave.py

# 4. Run the full test suite (all paid APIs mocked)
pytest

# 5. Start the FastAPI backend + live Mission Control UI (http://localhost:8000)
uvicorn app.main:app --reload

# 6. Optional: Start the Streamlit + pydeck CC dashboard (http://localhost:8501)
streamlit run dashboard/app.py
```

## Non-Negotiable Architecture Rules

1. **Fixed rules decide who gets alerted and when** (`config/rules.yaml` + `app/router/alert_rules.py`). No LLM output ever changes thresholds, timers, or recipient lists.
2. **Zero personal data to any LLM.** `app/ai/writer.py` receives block-level facts only; greetings are injected after generation. `app/ai/copilot.py` receives the anonymised schema only and executes read-only SQL against a stripped block-level SQLite snapshot (`app/db.py:export_anonymised_snapshot`) inside a **Daytona v2 sandbox** (1 vCPU / 1 GiB, auto-stop, deleted after query).
3. **No live location.** Residents and volunteers are placed by registered home block only.
4. **Unit numbers are locked** until a vetted volunteer accepts the specific task (`app/router/escalation.py:accept_task`). Maps, `/risk`, `/alerts`, and the copilot never expose unit numbers.
5. **Budget guards** (`app/ai/budget.py`): logs every paid call to `CostLog` and enforces daily token caps per model.
6. **Secrets only in `.env`** (git-ignored). See `.env.example`.

## Key Endpoints

- `GET /` — Live Mission Control web dashboard (Marine Parade geo-thermal map, alerts, escalation simulator, copilot chat, broadcasts, cost guard)
- `GET /docs` — Interactive OpenAPI docs
- `GET /health` — Integration readiness check (Qwen, Daytona, Telegram, OneMap, Nosana flag)
- `GET /risk` — Block-level 24h WBGT forecasts & aggregate resident counts (no PII)
- `POST /alerts/trigger` — Evaluate fixed safety rules and send/record alerts
- `POST /alerts/{id}/reply` — Handle `ok` / `help` check-in replies
- `POST /escalations/tick` — Advance fake/real clock for 30m reminders, 45m dispatch, 15m CC duty officer fallback
- `POST /tasks/{id}/action` — Volunteer `accept`, `arrive`, and `close` (`ok` / `brought_to_cool_place` / `called_995`)
- `POST /copilot/ask` — Schema-only SQL generation + Daytona sandbox execution + summary
- `POST /broadcasts/{id}/approve` — Human-in-the-loop approval for broadcast drafts
- `POST /replay/run` — Run full deterministic hot-day replay
- `GET /costs` — Daily token usage & estimated spend per model
