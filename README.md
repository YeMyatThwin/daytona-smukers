# Heatwave Alert Router — Marine Parade Pilot MVP

Predicts block-level heat stress (WBGT) **2–4 hours ahead** across HDB blocks in **Marine Parade, Singapore**, checks in on older and vulnerable residents on **Telegram** in 4 languages (EN / ZH / MS / TA) with a sheltered walking route to the nearest open cooling place, and escalates non-replies to **caregivers → 3 nearest vetted volunteers → Community Club (CC) duty officer** within 60 minutes.

> **Emergency safety invariant:** Every resident alert, caregiver update, volunteer task, and broadcast includes *"If this is an emergency, call 995."* This system never replaces SCDF 995.

---

## Features

- **F1 — Geo-Thermal Heat Map:** Block-level WBGT heat risk with 4 toggleable layers (heat/residents, cooling places, volunteers by home block, open tasks). Never displays unit numbers or live GPS.
- **F2 — Multilingual Telegram Alerts & Check-In Bot:** EN / ZH / MS / TA alerts via Qwen `qwen-flash` (block facts only), EN / ZH / MS voice notes via TTS, **I'm OK / I need help** buttons, caregiver-only enrolment fallback, delivery-failure caregiver alerts, quiet hours (`22:00–07:00` SGT with high-risk override), and same-day deduplication.
- **F3 — Predictive 24h WBGT Engine:** Live NEA WBGT + cached Open-Meteo hourly forecast + static per-block heat offsets + personal vulnerability risk score + confidence bands.
- **F4 — Cooling-Place Router:** OneMap SLA walking route to the nearest **open**, sheltered, barrier-free cooling place (with OneMap link and >10 min bus hint).
- **F5 — Nearby-Volunteer Escalation Network:** 30m reminder + caregiver notice → 45m (or instant "I need help") dispatch to 3 nearest vetted volunteers → unit number unlocked **only** for the accepting volunteer → 15m unaccepted fallback to CC duty officer.
- **F6 — Operator Copilot Dashboard:** Plain-language Q&A via Qwen `qwen-plus` (schema-only read-only SQL) executed inside a **Daytona sandbox** on a stripped anonymised SQLite snapshot, plus human-approved broadcast drafts and `qwen-flash` daily event summaries.
- **Stretch:** Voice reply ASR triage (`filters.VOICE`) and optional self-hosted Nosana GPU writer (`USE_NOSANA_WRITER=true`).

---

## Prerequisites

- **Python 3.11 – 3.13** (`python3 --version`)
- **Git**
- Optional API keys for live integrations (the app also runs cleanly in offline demo mode with deterministic fallbacks if any keys are omitted)

---

## 1. Fresh Setup

```bash
# Clone the repository
git clone https://github.com/YeMyatThwin/daytona-smukers.git
cd daytona-smukers

# Create and activate a virtual environment
python3 -m venv .venv
source .venv/bin/activate          # macOS / Linux
# .venv\Scripts\activate           # Windows PowerShell

# Install dependencies
pip install -r requirements.txt

# Create your local .env from the template (never commit .env!)
cp .env.example .env
```

---

## 2. Configure `.env`

Open `.env` and fill in the keys you want active:

| Variable | Required? | Purpose |
| --- | --- | --- |
| `DASHSCOPE_API_KEY` & `QWEN_BASE_URL` | Optional (for live AI) | QwenCloud / Alibaba Cloud Model Studio key (`qwen-flash` writer & daily summary, `qwen-plus` copilot SQL, TTS/ASR). *Note: Token Plan keys (`sk-sp-...`) may not support speech models; prefer a pay-as-you-go key (`sk-` / `sk-ws-`) on the Singapore endpoint.* |
| `DAYTONA_API_KEY` | Optional (for live sandboxes) | Executes copilot read-only SQL & offline heat-offset jobs inside isolated 1 vCPU / 1 GiB sandboxes (auto-deleted after each run). |
| `TELEGRAM_BOT_TOKEN` & `TELEGRAM_BOT_USERNAME` | Optional (for live bot) | Bot token from `@BotFather`. Enables real Telegram alerts, check-in buttons, caregiver notices, voice replies, and volunteer tasks. |
| `TELEGRAM_DUTY_OFFICER_CHAT_ID` | Optional | Numeric Telegram chat ID to receive 15-min unaccepted CC duty officer escalations. |
| `ONEMAP_EMAIL` & `ONEMAP_PASSWORD` | Optional | Live OneMap SLA walking directions (falls back cleanly to sheltered walkway estimation + OneMap directions link). |
| `DATA_GOV_SG_API_KEY` | Optional | Higher rate limit for NEA WBGT real-time API (free without key too). |
| `USE_NOSANA_WRITER` & `NOSANA_ENDPOINT` | Stretch (demo only) | Set `USE_NOSANA_WRITER=true` to route alert writing to a manually started Nosana GPU endpoint. Stop deployment after demo! |

---

## 3. Run the App

### Terminal 1 — FastAPI Backend & Live Mission Control UI
```bash
source .venv/bin/activate
uvicorn app.main:app --reload
```
- **Mission Control Dashboard:** http://127.0.0.1:8000
- **Interactive API Docs (Swagger):** http://127.0.0.1:8000/docs
- **Health & Integration Status:** http://127.0.0.1:8000/health

On startup, FastAPI automatically initializes `heatwave.db`, seeds Marine Parade blocks, cooling places, 20 residents, 5 caregivers, and 5 vetted volunteers, and pulls initial 24h WBGT forecasts.

### Terminal 2 (Optional) — Live Telegram Bot Listener
Required if you set `TELEGRAM_BOT_TOKEN` and want live `/start` enrolment, inline button replies, and voice-note handling without setting up a public webhook:
```bash
source .venv/bin/activate
python -m app.messaging.telegram_bot
```

### Terminal 3 (Optional) — Streamlit + pydeck CC Dashboard
```bash
source .venv/bin/activate
streamlit run dashboard/app.py
```
- **Streamlit Dashboard:** http://127.0.0.1:8501

---

## 4. Testing Live Telegram Enrolment & Alerts

A Telegram bot cannot message anyone until they press **Start** first. With **Terminal 1** and **Terminal 2** running, open your bot in Telegram and send one of the pre-seeded enrolment codes from `data/static/seed_data.json`:

| Role | Enrolment Command | Details |
| --- | --- | --- |
| Resident (Mandarin, high-vuln) | `/start ENROL-MEI` | Mdm Mei · Blk 81 Marine Parade Central (`zh`) |
| Resident (English, high-vuln) | `/start ENROL-PILLAI` | Mr Pillai · Blk 77 Marine Drive (`en`) |
| Resident (Malay) | `/start ENROL-RAHMAN` | Uncle Rahman · Blk 77 Marine Drive (`ms`) |
| Resident (Tamil, high-vuln) | `/start ENROL-LAKSHMI` | Mdm Lakshmi · Blk 81 Marine Parade Central (`ta`) |
| Caregiver (for Mdm Mei) | `/start CG-WEILING` | Wei Ling — receives high-risk copies & escalation notices |
| Vetted Volunteer | `/start VOL-ARJUN` | Arjun · Blk 81 (or `VOL-JIAHAO`, `VOL-NURUL`) |

- Send `/stop` anytime to test resident opt-out.
- Once enrolled, click **Simulate Hot Afternoon & Alert** in http://127.0.0.1:8000 to receive a live alert with **I'm OK / I need help** buttons in Telegram.

---

## 5. Offline Jobs, Demo Reset & Tests

```bash
source .venv/bin/activate

# Run full test suite (32 tests — all paid APIs mocked, $0 spent)
pytest -v

# Run deterministic fake-clock heatwave replay in terminal (no paid API calls)
python jobs/replay_heatwave.py

# Recompute static per-block heat offsets into data/static/block_offsets.csv
python jobs/build_heat_offsets.py             # local
python jobs/build_heat_offsets.py --daytona   # inside Daytona v2 sandbox

# Reset demo database to a clean seeded state before presenting
rm -f heatwave.db
```

---

## 6. Quick 2-Minute Demo Script

1. **Geo-Thermal Map (`F1/F3`):** Open http://127.0.0.1:8000, click a hot block (e.g., **Blk 81**, `+2.79°C`) vs. a cool block (**Blk 12**, `+0.39°C`), and toggle the 4 map layers.
2. **Trigger Alert (`F2/F4`):** Click **Simulate Hot Afternoon & Alert** → check Telegram (or the **Alerts & Escalations** tab) for localized alert text, sheltered walking route, OneMap link, and 995 footer.
3. **Escalation Chain (`F5`):** Tap **I'm OK** on one resident, then click **Clock +31m → +46m → +62m** to walk through 30m reminders, 3-volunteer task dispatch, unit-number unlock on **Accept**, and 60m CC duty officer escalation.
4. **Operator Copilot (`F6`):** Open **Operator Copilot**, run *"Which blocks have the most non-replies today?"* to show the exact read-only SQL + Daytona sandbox execution, generate a **Daily Summary**, and approve a drafted broadcast in **Broadcasts & Cost Guard**.

---

## Non-Negotiable Architecture Rules

1. **Fixed rules decide who gets alerted and when** (`config/rules.yaml` + `app/router/alert_rules.py`). LLMs never change thresholds, timers, or recipients.
2. **Zero personal data to any LLM.** `app/ai/writer.py` receives block-level facts only; `app/ai/copilot.py` receives schema only and queries an anonymised block-level snapshot (`app/db.py:export_anonymised_snapshot`).
3. **No live location.** Registered home blocks only. Unit numbers unlock solely for the single vetted volunteer who accepts a task.
4. **Mandatory 995 footer** on every alert, caregiver notice, volunteer task, and broadcast.
5. **Budget guards** (`app/ai/budget.py`) log every paid call to `CostLog` and enforce daily token caps per model.
6. **Secrets only in `.env`** (git-ignored).

---

## Troubleshooting

- **Port 8000 already in use:** Run on another port: `uvicorn app.main:app --reload --port 8001` (and set `API_BASE_URL=http://127.0.0.1:8001` if running Streamlit).
- **Telegram alert not received:** Make sure you sent `/start ENROL-...` to your bot while `python -m app.messaging.telegram_bot` is running, and remember alerts deduplicate once per resident per day (`rm -f heatwave.db` resets demo state).
- **`qwen_token_plan_warning: true` in `/health`:** Your key starts with `sk-sp-` or points at a Token Plan endpoint; swap to a Singapore pay-as-you-go key (`sk-` / `sk-ws-`) in `.env` if Qwen rejects app or TTS calls.
