# Heatwave Alert Router — build brief for Claude Code

Read this file first. The full product spec is the PRD (Claude Doc "Heatwave Alert Router PRD"); this file is the build-ready summary. If this file and the PRD disagree, ask the team.

## What we are building

A service that warns older and vulnerable residents in one Singapore town (pilot: Marine Parade) about dangerous heat 2–6 hours ahead, on **Telegram only**. Each alert has a route to the nearest cool place and two buttons: **I'm OK** / **I need help**. Anyone who doesn't reply is escalated to a caregiver, then to the nearest volunteer, then to the CC duty officer. CC staff get a web dashboard with a map and a plain-language copilot.

This is a hackathon MVP. Prefer simple, working, demoable code over infrastructure.

## Non-negotiable rules

1. **Fixed rules decide who gets alerted and when.** Thresholds, escalation timers and recipient lists live in `config/rules.yaml`. The LLM only writes message text and summaries. Never let model output change a recipient list or a threshold.
2. **No personal data to any LLM.** Send block-level facts only (risk level, block, cool place, language). Fill names and unit numbers into the text after generation.
3. **No live location.** Residents and volunteers are placed by registered home block only.
4. **Every message includes "If this is an emergency, call 995."** The system never replaces 995.
5. **Secrets only in `.env`** (git-ignored). Never print, log or commit keys. `.env.example` lists the names.
6. **Budget guards are part of the MVP:** log the cost of every paid call, enforce a daily token cap per model, and never leave a Nosana deployment running.

## Suggested stack (change if the team prefers)

- Python 3.12, `uv` for dependencies
- FastAPI for the internal API and Telegram webhook
- APScheduler for the 15-minute data job and escalation timers
- SQLite via SQLModel (one file; move to Postgres later)
- `python-telegram-bot` for the bot
- Streamlit + pydeck for the CC dashboard (map + copilot chat)
- `openai` Python SDK pointed at Qwen's OpenAI-compatible endpoint
- `daytona` Python SDK for sandboxes

## Repo layout

```
heatwave-router/
  CLAUDE.md
  .env.example
  config/rules.yaml          # WBGT bands, lead times, escalation timers, quiet hours
  data/static/               # per-block heat offsets, cooling places, seed residents
  app/
    main.py                  # FastAPI app + scheduler start
    db.py, models.py         # Resident, Caregiver, Volunteer, CoolPlace, Block, Alert, Task, CostLog
    ingest/                  # nea_wbgt.py, open_meteo.py (live endpoints only)
    risk/                    # wbgt_forecast.py, block_risk.py
    router/                  # alert_rules.py, escalation.py
    messaging/               # telegram_bot.py, templates.py
    ai/                      # qwen_client.py, writer.py, tts.py, asr.py, copilot.py, budget.py
    routing/onemap.py        # walking route to nearest open cool place
    sandbox/daytona_runner.py
  dashboard/app.py           # Streamlit
  jobs/                      # offline: build_heat_offsets.py, replay_heatwave.py
  tests/
```

## Live API endpoints (only these four at runtime)

Check each one against its current docs before coding against it.

| Endpoint | Use | Notes |
| --- | --- | --- |
| NEA WBGT real-time API (data.gov.sg) | Observed WBGT at 15 stations, every 15 min | Dataset page: https://data.gov.sg/datasets/d_5406ce77e1d364f43317cb3e9f3d6725/view. Free; optional API key for higher limits |
| Open-Meteo forecast | Hourly temperature, humidity, wind, shortwave radiation, wet-bulb temperature, 24 h ahead | https://open-meteo.com/en/docs. Free tier is non-commercial; cache one call per area per hour |
| OneMap routing (SLA) | Walking route to cool place | Needs a registered account and token |
| Telegram Bot API | Alerts, buttons, voice notes, replies | Bot can't message a user until they press Start. Free bulk sending is ~30 msg/s |

Everything else is a static dataset processed offline into `data/static/` (Landsat surface temperature, URA building footprints, URA parks/open space).

## AI services and models

| Use case | Feature | Model / service | Module |
| --- | --- | --- | --- |
| Write alert text in EN / ZH / MS / TA | F2 | Qwen `qwen-flash` | `ai/writer.py` |
| Voice note (EN, ZH, MS only; Tamil is text-only) | F2 | Qwen `qwen-audio-3.1-tts-flash` | `ai/tts.py` |
| Voice reply transcription + sorting (stretch) | F2, F5 | Qwen `qwen3-asr-flash-realtime` then `qwen-flash` | `ai/asr.py` |
| Staff copilot | F6 | Qwen `qwen-plus` writes read-only SQL; Daytona runs it on a copy of the DB | `ai/copilot.py`, `sandbox/daytona_runner.py` |
| Daily event summary | F6 | Qwen `qwen-flash` | `ai/copilot.py` |
| Per-block heat offsets, threshold replays | F1, F3 | Daytona sandbox, no LLM | `jobs/` |
| Self-hosted alert writer (demo only) | F2 | Open Qwen model on a Nosana GPU | `ai/writer.py` behind a flag |

Model names change often. Confirm the exact IDs in the Qwen console, and keep them in `.env`, not in code.

**Qwen key warning:** the team's current key is a Token Plan key (`sk-sp-...`, endpoint `token-plan.maas.qwencloudapi.com`). Token Plan is meant for AI coding tools and may not cover speech models or app backends. For the app, use a pay-as-you-go key (`sk-` / `sk-ws-`) on the Singapore endpoint. Make `QWEN_BASE_URL` and the key swappable, and fail loudly if a model returns a permission error.

## Budgets

| Service | Credit | Guard |
| --- | --- | --- |
| Qwen | US$10 | `ai/budget.py`: daily token cap per model, log tokens and estimated cost per call to `CostLog` |
| Daytona | US$100 | Default sandbox 1 vCPU / 1 GiB; set an auto-stop; delete sandboxes after each copilot query |
| Nosana | US$10 | Demo only. Start manually, stop after. Never call it from the scheduler |

## Core logic

**Forecast (F3).** For each area: Open-Meteo hourly forecast → estimate WBGT (use a published approximation, e.g. the ECMWF `thermofeel` library; check it before use) → correct the bias against the nearest NEA station's latest reading → add the block's static heat offset. Output: forecast WBGT per block for the next 24 h.

**Alert bands (from `config/rules.yaml`):**

| Forecast WBGT for the block | Standard resident | High-vulnerability resident |
| --- | --- | --- |
| < 31 °C | none | none |
| 31 to < 33 °C | morning advisory | alert 2 h ahead + cool-place route |
| ≥ 33 °C | alert 2 h ahead + route | alert 4 h ahead, caregiver copied |

**Escalation (F2 → F5):**
1. Telegram alert sent. If delivery fails or the bot is blocked → notify caregiver.
2. No button tap in 30 min → one reminder + caregiver notification.
3. Still no reply at 45 min, or "I need help" → offer a task to the 3 nearest volunteers by home block; first to accept gets it.
4. No volunteer accepts in 15 min → alert the CC duty officer.
5. The volunteer records an outcome: OK / brought to a cool place / called 995.

Quiet hours 22:00–07:00, except during active high-risk events.

**Copilot (F6).** The staff question goes to `qwen-plus` with the DB schema (no rows). It returns one read-only SQL query. Run it in a Daytona sandbox against an anonymised copy of the DB (block-level only). Qwen then summarises the result. Every answer shows the query it ran. Drafted broadcasts need a human approval click before anything is sent.

## Build order (each step ends with a demo-able check)

1. **Skeleton:** repo, `.env` loading, DB models, seed data (20 fake residents, 5 volunteers, 4 cool places across 3 Marine Parade blocks). *Check:* `pytest` passes; the seed loads.
2. **Telegram loop:** bot with Start enrolment (deep link carries an enrolment code), alert message with two buttons, replies stored. *Check:* a test user gets an alert and the tap is logged.
3. **Live data + risk:** NEA + Open-Meteo ingest every 15 min, WBGT forecast per block. *Check:* `/risk` endpoint lists blocks with forecast WBGT.
4. **Rules + escalation:** bands and timers from config; caregiver and volunteer tasks. *Check:* `jobs/replay_heatwave.py` replays a past hot day with a fake clock and prints every alert and escalation.
5. **AI writer + TTS:** multilingual text with `qwen-flash`, voice notes for EN/ZH/MS, cost logging. *Check:* the same alert in 4 languages; a CostLog row per call.
6. **Routing:** OneMap walking route to the nearest open cool place, sent as text plus a map link. *Check:* every alert has a route.
7. **Dashboard + copilot:** Streamlit map (heat by block, residents by block count, open tasks) and the copilot chat via Daytona. *Check:* "Which blocks have the most non-replies today?" returns a correct answer with its SQL shown.
8. **Offline heat offsets:** `jobs/build_heat_offsets.py` run in a Daytona sandbox; writes `data/static/block_offsets.csv`. *Check:* hotter blocks show higher offsets.
9. **Stretch:** voice replies (ASR), Nosana self-hosted writer behind `USE_NOSANA_WRITER=true`.

## Testing

- Unit tests for the alert bands, escalation timers and quiet hours. These are safety logic, so they need full coverage.
- A replay test using recorded NEA readings and a fake clock.
- Mock all paid APIs in tests. No test may spend credits.

## Out of scope for the MVP

WhatsApp or SMS, live location, grid-demand data, Cooling Singapore models, cooling-place capacity, islandwide coverage.
