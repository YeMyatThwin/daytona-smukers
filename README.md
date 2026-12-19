# Heatwave Alert Router

Warns older residents in Marine Parade about dangerous heat on Telegram, then escalates anyone who does not reply. One Python process runs the bot, scheduler, API and staff dashboard.

## Run

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env            # fill in; never commit it
.venv/bin/python -m app.main    # http://127.0.0.1:8000, any username, DASHBOARD_PASSWORD
.venv/bin/python -m app.models.seed          # list enrolment codes
.venv/bin/python -m jobs.replay_heatwave     # replay 12 May 2026; sends and spends nothing
.venv/bin/python -m pytest -q
```

To enrol a tester, set `TELEGRAM_BOT_TOKEN` (from BotFather), then have them open `https://t.me/<bot>?start=<code>`. Use "Run a drill" on the dashboard to send a test alert.

## Structure (MVC)

- `app/models/`: tables, database session, seed data
- `app/views/`: Telegram message templates, dashboard page
- `app/controllers/`: `alerts.py` (rules, escalation, enrolment), `copilot.py`, `web.py`
- `app/services/`: weather, routing, Qwen, Telegram
- `config/rules.yaml`: thresholds and timers

## Before real use

- `heat_offset` values in `data/static/block_offsets.csv` are placeholders, not satellite results.
- Cool-place opening hours are placeholders. Confirm them with the CC.
- Have native speakers check the Chinese, Malay and Tamil templates.
- All seeded people are fake.

Weather data: Open-Meteo (CC BY 4.0) and NEA via data.gov.sg. Map data: OpenStreetMap contributors.
