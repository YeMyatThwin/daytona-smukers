"""Tests for alert deduplication, live Telegram delivery/fallback, caregiver enrolment, daily summary LLM, and voice ASR."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlmodel import Session, select

from app.ai.budget import summarize_costs
from app.ai.copilot import generate_daily_summary
from app.db import get_engine, init_db
from app.ingest.open_meteo import generate_synthetic_hot_day
from app.messaging.telegram_bot import process_voice_reply_for_chat
from app.models import Alert, Caregiver, Resident
from app.risk.block_risk import refresh_forecasts
from app.router.dispatcher import run_alert_cycle
from app.router.escalation import run_escalation_tick
from app.seed import seed_database

SGT = timezone(timedelta(hours=8))


def _seeded_session() -> Session:
    eng = get_engine("sqlite:///:memory:")
    init_db(eng)
    s = Session(eng)
    seed_database(s)
    return s


def test_alert_cycle_deduplicates_and_routes_telegram_and_caregiver_fallbacks():
    s = _seeded_session()
    now = datetime(2026, 5, 14, 10, 0, tzinfo=SGT)
    hourly = generate_synthetic_hot_day(now, peak_temp_c=35.0)
    asyncio.run(refresh_forecasts(s, use_synthetic_if_offline=True, hourly_override=hourly, now=now))

    # Configure Telegram chat IDs:
    # R-001 (high-vuln, has caregiver CG-01): resident chat fails delivery -> caregiver alerted
    # R-003 (high-vuln, has caregiver CG-03): resident has NO Telegram -> routed via caregiver account
    # R-004 (high-vuln, has caregiver CG-04): resident chat succeeds -> caregiver gets high-risk copy
    r1 = s.get(Resident, "R-001")
    r1.telegram_chat_id = "chat_blocked"
    cg1 = s.get(Caregiver, "CG-01")
    cg1.telegram_chat_id = "cg_chat_1"

    r3 = s.get(Resident, "R-003")
    r3.telegram_chat_id = None
    cg3 = s.get(Caregiver, "CG-03")
    cg3.telegram_chat_id = "cg_chat_3"

    r4 = s.get(Resident, "R-004")
    r4.telegram_chat_id = "chat_ok"
    cg4 = s.get(Caregiver, "CG-04")
    cg4.telegram_chat_id = "cg_chat_4"
    s.commit()

    sent_calls = []
    caregiver_calls = []

    async def fake_send(chat_id, alert_id, text, language="en", voice_note_path=None, with_buttons=True):
        sent_calls.append((chat_id, alert_id, with_buttons))
        return chat_id != "chat_blocked"

    async def fake_cg_send(session, resident, alert, reason):
        caregiver_calls.append((resident.resident_id, reason))
        return True

    first = asyncio.run(
        run_alert_cycle(
            s,
            now=now,
            use_ai_writer=False,
            dedupe=True,
            send_fn=fake_send,
            caregiver_send_fn=fake_cg_send,
        )
    )
    assert first["alerts_created"] >= 3
    assert first["delivery_failed"] >= 1
    assert first["telegram_sent"] >= 2

    # Verify R-001 failed delivery and triggered caregiver alert
    a1 = s.exec(select(Alert).where(Alert.resident_id == "R-001")).one()
    assert a1.status == "delivery_failed"
    assert a1.caregiver_notified is True
    assert any(rid == "R-001" and "failed" in reason.lower() for rid, reason in caregiver_calls)

    # Verify R-003 routed via caregiver account
    a3 = s.exec(select(Alert).where(Alert.resident_id == "R-003")).one()
    assert a3.delivery_channel == "telegram_caregiver"
    assert a3.caregiver_notified is True
    assert any(cid == "cg_chat_3" for cid, _, _ in sent_calls)

    # Verify R-004 succeeded AND caregiver got 4h high-risk copy
    a4 = s.exec(select(Alert).where(Alert.resident_id == "R-004")).one()
    assert a4.status == "sent"
    assert any(rid == "R-004" and "high-risk" in reason.lower() for rid, reason in caregiver_calls)

    # Running again 15 minutes later MUST deduplicate (zero duplicate alerts)
    second = asyncio.run(
        run_alert_cycle(
            s,
            now=now + timedelta(minutes=15),
            use_ai_writer=False,
            dedupe=True,
            send_fn=fake_send,
            caregiver_send_fn=fake_cg_send,
        )
    )
    assert second["alerts_created"] == 0
    assert second["skipped_duplicate"] == first["alerts_created"]


def test_escalation_tick_returns_ids_for_outbound_dispatch():
    s = _seeded_session()
    t0 = datetime(2026, 5, 14, 10, 0, tzinfo=timezone.utc)
    alert = Alert(
        resident_id="R-001",
        block_id="MP-BLK-81",
        target_time=t0 + timedelta(hours=4),
        forecast_wbgt_c=34.0,
        band="high",
        action="alert",
        language="zh",
        vulnerability_tier="high",
        status="sent",
        check_in_required=True,
        sent_at=t0,
    )
    s.add(alert)
    s.commit()
    s.refresh(alert)

    t30 = run_escalation_tick(s, now=t0 + timedelta(minutes=30))
    assert alert.id in t30.reminded_alert_ids

    t45 = run_escalation_tick(s, now=t0 + timedelta(minutes=45))
    assert len(t45.dispatched_task_ids) == 1

    t60 = run_escalation_tick(s, now=t0 + timedelta(minutes=60))
    assert t45.dispatched_task_ids[0] in t60.duty_officer_task_ids


def test_daily_summary_calls_qwen_flash_with_zero_pii_and_logs_cost():
    s = _seeded_session()
    captured = {}

    class FakeCompletions:
        def create(self, **kwargs):
            captured["model"] = kwargs["model"]
            captured["messages"] = kwargs["messages"]
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Marine Parade saw 0 open escalations today."))],
                usage=SimpleNamespace(prompt_tokens=110, completion_tokens=20),
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    res = generate_daily_summary(s, client_override=fake_client)
    assert res["fallback_used"] is False
    assert "Marine Parade" in res["summary"]
    assert "Mdm Mei" not in str(captured["messages"])
    assert "#05-12" not in str(captured["messages"])
    assert summarize_costs(s)["total_calls"] == 1


def test_voice_reply_asr_pipeline_routes_ok_and_help(tmp_path, monkeypatch):
    s = _seeded_session()
    t0 = datetime(2026, 5, 14, 10, 0, tzinfo=timezone.utc)
    r1 = s.get(Resident, "R-001")
    r1.telegram_chat_id = "voice_chat_1"
    s.add(r1)
    alert = Alert(
        resident_id="R-001",
        block_id="MP-BLK-81",
        target_time=t0 + timedelta(hours=4),
        forecast_wbgt_c=34.0,
        band="high",
        action="alert",
        language="zh",
        vulnerability_tier="high",
        status="sent",
        check_in_required=True,
        sent_at=t0,
    )
    s.add(alert)
    s.commit()

    dummy_ogg = tmp_path / "reply.ogg"
    dummy_ogg.write_bytes(b"OggS")

    monkeypatch.setattr(
        "app.messaging.telegram_bot.transcribe_and_classify_voice_reply",
        lambda session, path: {"transcript": "I feel dizzy, please help", "intent": "help", "fallback_used": False},
    )
    res = process_voice_reply_for_chat(s, "voice_chat_1", dummy_ogg, now=t0 + timedelta(minutes=5))
    assert res["handled"] is True
    assert res["intent"] == "help"
    assert res["status"] == "needs_help"
    assert res["task_id"] is not None
