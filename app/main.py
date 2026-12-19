"""FastAPI application for Heatwave Alert Router (Marine Parade pilot)."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from sqlmodel import Session, select

from app.ai.budget import summarize_costs
from app.ai.copilot import ask_copilot, generate_daily_summary
from app.config import BASE_DIR, get_rules, get_settings
from app.db import get_engine, get_session, init_db, session_dependency
from app.messaging.telegram_bot import dispatch_escalation_notifications
from app.models import (
    Alert,
    AuditEvent,
    Block,
    BroadcastDraft,
    CoolPlace,
    ForecastSnapshot,
    Resident,
    Task,
    Volunteer,
)
from app.risk.block_risk import get_vulnerability_tier, refresh_forecasts
from app.router.dispatcher import run_alert_cycle
from app.router.escalation import (
    accept_task,
    close_task,
    mark_task_arrived,
    record_resident_reply,
    run_escalation_tick,
)
from app.seed import seed_database

SGT = timezone(timedelta(hours=8))
_scheduler = None


def _start_scheduler() -> None:
    global _scheduler
    settings = get_settings()
    if not settings.scheduler_enabled:
        return
    try:
        import asyncio
        from apscheduler.schedulers.background import BackgroundScheduler

        rules = get_rules()
        interval_min = int(rules["forecast"]["ingest_interval_minutes"])

        def job_tick():
            async def _run():
                with get_session() as s:
                    now_sgt = datetime.now(SGT)
                    try:
                        await refresh_forecasts(s, use_synthetic_if_offline=True, now=now_sgt)
                    except Exception:
                        pass
                    try:
                        await run_alert_cycle(s, now=now_sgt, use_ai_writer=True, dedupe=True)
                    except Exception:
                        pass
                    tick = run_escalation_tick(s, now=datetime.now(timezone.utc))
                    await dispatch_escalation_notifications(s, tick)

            asyncio.run(_run())

        _scheduler = BackgroundScheduler(timezone="Asia/Singapore")
        _scheduler.add_job(job_tick, "interval", minutes=interval_min, id="heatwave_15m_tick", replace_existing=True)
        _scheduler.start()
    except Exception:
        _scheduler = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    with get_session() as s:
        seed_database(s)
        existing_fc = s.exec(select(ForecastSnapshot)).first()
        if existing_fc is None:
            await refresh_forecasts(s, use_synthetic_if_offline=True, synthetic_peak_temp_c=34.5)
    _start_scheduler()
    try:
        yield
    finally:
        if _scheduler is not None:
            try:
                _scheduler.shutdown(wait=False)
            except Exception:
                pass


app = FastAPI(
    title="Heatwave Alert Router API",
    description="Predictive block-level heatwave warning & volunteer escalation router for Marine Parade, Singapore.",
    version="0.1.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------
class TriggerAlertsRequest(BaseModel):
    simulated_time_iso: str | None = None
    force_hot_peak_c: float | None = None
    use_ai_writer: bool = True
    generate_tts: bool = False
    dedupe: bool = True


class AlertReplyRequest(BaseModel):
    reply: str  # "ok" | "help"


class TaskActionRequest(BaseModel):
    action: str  # "accept" | "arrive" | "close"
    volunteer_id: str | None = None
    outcome: str | None = None  # "ok" | "brought_to_cool_place" | "called_995"
    notes: str = ""


class CopilotAskRequest(BaseModel):
    question: str
    prefer_daytona: bool = True


class BroadcastCreateRequest(BaseModel):
    title: str
    target_band: str = "moderate"
    block_scope: str = "all"
    language: str = "en"
    body_text: str


class BroadcastApproveRequest(BaseModel):
    approved_by: str
    approve: bool = True


class ReplayRequest(BaseModel):
    advance_minutes: int = 0


# ---------------------------------------------------------------------------
# UI Landing Route (Live Mission Control Dashboard)
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
def serve_mission_control():
    static_index = BASE_DIR / "app" / "static" / "index.html"
    if static_index.exists():
        return FileResponse(static_index)
    return JSONResponse({"service": "heatwave-alert-router", "docs": "/docs"})


# ---------------------------------------------------------------------------
# Health & System Status
# ---------------------------------------------------------------------------
@app.get("/health")
def health():
    settings = get_settings()
    return {
        "status": "ok",
        "pilot_area": get_rules()["pilot_area"],
        "integrations": {
            "qwen_configured": settings.is_qwen_configured(),
            "qwen_token_plan_warning": settings.is_token_plan_key() if settings.is_qwen_configured() else False,
            "daytona_configured": settings.is_daytona_configured(),
            "telegram_configured": settings.is_telegram_configured(),
            "onemap_configured": settings.is_onemap_configured(),
            "nosana_writer_enabled": settings.use_nosana_writer and settings.is_nosana_configured(),
        },
        "time_sgt": datetime.now(SGT).isoformat(),
    }


@app.get("/stats")
def get_stats(session: Session = Depends(session_dependency)):
    blocks = session.exec(select(Block)).all()
    residents = session.exec(select(Resident)).all()
    active_residents = [r for r in residents if not r.opted_out]
    volunteers = session.exec(select(Volunteer)).all()
    alerts = session.exec(select(Alert)).all()
    tasks = session.exec(select(Task)).all()
    places = session.exec(select(CoolPlace)).all()

    replied = sum(1 for a in alerts if a.status in {"replied_ok", "needs_help", "closed"})
    non_replies = sum(1 for a in alerts if a.status in {"sent", "reminded", "escalated", "delivery_failed"})
    open_tasks = sum(1 for t in tasks if t.status != "closed")
    duty_officer_alerts = sum(1 for t in tasks if t.status == "duty_officer_alerted")

    return {
        "blocks": len(blocks),
        "cooling_places": len(places),
        "enrolled_residents": len(active_residents),
        "high_vulnerability_residents": sum(1 for r in active_residents if get_vulnerability_tier(r) == "high"),
        "vetted_volunteers": sum(1 for v in volunteers if v.vetted),
        "alerts_total": len(alerts),
        "alerts_replied": replied,
        "alerts_non_replies": non_replies,
        "reply_rate_pct": round((replied / len(alerts)) * 100, 1) if alerts else 0.0,
        "tasks_total": len(tasks),
        "tasks_open": open_tasks,
        "duty_officer_alerts": duty_officer_alerts,
        "costs": summarize_costs(session),
    }


# ---------------------------------------------------------------------------
# Risk, Blocks & Cooling Places (F1, F3) — NEVER exposes unit numbers!
# ---------------------------------------------------------------------------
@app.get("/risk")
def get_risk(session: Session = Depends(session_dependency)):
    blocks = session.exec(select(Block)).all()
    forecasts = session.exec(select(ForecastSnapshot)).all()
    residents = session.exec(select(Resident)).all()
    volunteers = session.exec(select(Volunteer)).all()
    alerts = session.exec(select(Alert)).all()
    tasks = session.exec(select(Task)).all()

    by_block: dict[str, list[ForecastSnapshot]] = {}
    for f in forecasts:
        by_block.setdefault(f.block_id, []).append(f)

    payload = []
    for b in blocks:
        b_fc = sorted(by_block.get(b.block_id, []), key=lambda x: x.horizon_hours)
        peak = max(b_fc, key=lambda x: x.forecast_wbgt_c) if b_fc else None
        current = b_fc[0] if b_fc else None
        b_res = [r for r in residents if r.block_id == b.block_id and not r.opted_out]
        b_vols = [v for v in volunteers if v.block_id == b.block_id and v.vetted]
        b_non_replies = sum(
            1 for a in alerts if a.block_id == b.block_id and a.status in {"sent", "reminded", "escalated", "delivery_failed"}
        )
        b_open_tasks = sum(1 for t in tasks if t.block_id == b.block_id and t.status != "closed")
        payload.append(
            {
                "block_id": b.block_id,
                "name": b.name,
                "planning_area": b.planning_area,
                "lat": b.lat,
                "lon": b.lon,
                "building_density": b.building_density,
                "tree_cover_pct": b.tree_cover_pct,
                "open_space_pct": b.open_space_pct,
                "heat_offset_c": b.heat_offset_c,
                # Strictly aggregate counts — zero unit numbers or names!
                "resident_count": len(b_res),
                "high_vulnerability_count": sum(1 for r in b_res if get_vulnerability_tier(r) == "high"),
                "volunteer_count": len(b_vols),
                "non_reply_count": b_non_replies,
                "open_task_count": b_open_tasks,
                "current_wbgt_c": current.forecast_wbgt_c if current else None,
                "current_band": current.band if current else "low",
                "peak_wbgt_c": peak.forecast_wbgt_c if peak else None,
                "peak_band": peak.band if peak else "low",
                "peak_time": peak.target_time.isoformat() if peak else None,
                "confidence_low_c": peak.confidence_low_c if peak else None,
                "confidence_high_c": peak.confidence_high_c if peak else None,
                "low_confidence": any(f.low_confidence for f in b_fc[:6]) if b_fc else True,
                "source": current.source if current else "none",
                "hourly": [
                    {
                        "horizon_hours": f.horizon_hours,
                        "target_time": f.target_time.isoformat(),
                        "forecast_wbgt_c": f.forecast_wbgt_c,
                        "confidence_low_c": f.confidence_low_c,
                        "confidence_high_c": f.confidence_high_c,
                        "band": f.band,
                    }
                    for f in b_fc[:24]
                ],
            }
        )

    payload.sort(key=lambda x: (x["peak_wbgt_c"] or 0.0), reverse=True)
    return {
        "pilot_area": get_rules()["pilot_area"],
        "wbgt_bands": get_rules()["wbgt_bands"],
        "blocks": payload,
    }


@app.post("/risk/refresh")
async def trigger_risk_refresh(
    peak_temp_c: float | None = Query(default=None),
    session: Session = Depends(session_dependency),
):
    result = await refresh_forecasts(
        session,
        use_synthetic_if_offline=True,
        synthetic_peak_temp_c=peak_temp_c or 34.5,
    )
    return result


@app.get("/cooling-places")
def list_cooling_places(session: Session = Depends(session_dependency)):
    places = session.exec(select(CoolPlace)).all()
    return {"cooling_places": [p.model_dump() for p in places]}


# ---------------------------------------------------------------------------
# Alerts & Escalation (F2, F4, F5)
# ---------------------------------------------------------------------------
@app.get("/alerts")
def list_alerts(session: Session = Depends(session_dependency)):
    alerts = session.exec(select(Alert).order_by(Alert.sent_at.desc())).all()
    blocks = {b.block_id: b.name for b in session.exec(select(Block)).all()}
    places = {p.place_id: p.name for p in session.exec(select(CoolPlace)).all()}
    # Block-level safe view (no resident unit numbers!)
    return {
        "alerts": [
            {
                "id": a.id,
                "resident_id": a.resident_id,
                "block_id": a.block_id,
                "block_name": blocks.get(a.block_id, a.block_id),
                "target_time": a.target_time.isoformat(),
                "forecast_wbgt_c": a.forecast_wbgt_c,
                "band": a.band,
                "action": a.action,
                "language": a.language,
                "vulnerability_tier": a.vulnerability_tier,
                "personal_risk_score": a.personal_risk_score,
                "cool_place_name": places.get(a.cool_place_id or "", ""),
                "route_text": a.route_text,
                "route_url": a.route_url,
                "message_text": a.message_text,
                "voice_note_path": a.voice_note_path,
                "status": a.status,
                "check_in_required": a.check_in_required,
                "caregiver_notified": a.caregiver_notified,
                "reminder_sent": a.reminder_sent,
                "sent_at": a.sent_at.isoformat() if a.sent_at else None,
                "replied_at": a.replied_at.isoformat() if a.replied_at else None,
            }
            for a in alerts
        ]
    }


@app.post("/alerts/trigger")
async def trigger_alerts_cycle(
    body: TriggerAlertsRequest,
    session: Session = Depends(session_dependency),
):
    """Evaluate fixed safety rules for all residents and dispatch alerts (deduplicated + Telegram wired)."""
    now = (
        datetime.fromisoformat(body.simulated_time_iso.replace("Z", "+00:00"))
        if body.simulated_time_iso
        else datetime.now(SGT)
    )
    if body.force_hot_peak_c is not None:
        from app.ingest.open_meteo import generate_synthetic_hot_day

        hot_hourly = generate_synthetic_hot_day(now, peak_temp_c=body.force_hot_peak_c)
        await refresh_forecasts(
            session,
            use_synthetic_if_offline=True,
            hourly_override=hot_hourly,
            now=now,
        )

    return await run_alert_cycle(
        session=session,
        now=now,
        use_ai_writer=body.use_ai_writer,
        generate_tts=body.generate_tts,
        dedupe=body.dedupe,
    )


@app.post("/alerts/{alert_id}/reply")
def api_alert_reply(
    alert_id: int,
    body: AlertReplyRequest,
    session: Session = Depends(session_dependency),
):
    alert = session.get(Alert, alert_id)
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    try:
        return record_resident_reply(session, alert, body.reply, now=datetime.now(timezone.utc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/escalations/tick")
async def api_escalation_tick(
    body: ReplayRequest,
    session: Session = Depends(session_dependency),
):
    now = datetime.now(timezone.utc) + timedelta(minutes=body.advance_minutes)
    res = run_escalation_tick(session, now=now)
    notified = await dispatch_escalation_notifications(session, res)
    return {
        "simulated_now": now.isoformat(),
        "delivery_failed_caregiver_alerts": res.delivery_failed_caregiver_alerts,
        "reminders_sent": res.reminders_sent,
        "tasks_dispatched": res.tasks_dispatched,
        "duty_officer_alerts": res.duty_officer_alerts,
        "telegram_notifications": notified,
    }


@app.get("/tasks")
def list_tasks(session: Session = Depends(session_dependency)):
    tasks = session.exec(select(Task).order_by(Task.created_at.desc())).all()
    blocks = {b.block_id: b.name for b in session.exec(select(Block)).all()}
    return {
        "tasks": [
            {
                "id": t.id,
                "alert_id": t.alert_id,
                "block_id": t.block_id,
                "block_name": blocks.get(t.block_id, t.block_id),
                "offered_volunteer_ids": t.offered_volunteer_ids.split(",") if t.offered_volunteer_ids else [],
                "accepted_volunteer_id": t.accepted_volunteer_id,
                "status": t.status,
                "outcome": t.outcome,
                "notes": t.notes,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "accepted_at": t.accepted_at.isoformat() if t.accepted_at else None,
                "duty_officer_alerted_at": t.duty_officer_alerted_at.isoformat() if t.duty_officer_alerted_at else None,
                "closed_at": t.closed_at.isoformat() if t.closed_at else None,
            }
            for t in tasks
        ]
    }


@app.post("/tasks/{task_id}/action")
def api_task_action(
    task_id: int,
    body: TaskActionRequest,
    session: Session = Depends(session_dependency),
):
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    now = datetime.now(timezone.utc)

    if body.action == "accept":
        if not body.volunteer_id:
            raise HTTPException(status_code=400, detail="volunteer_id required")
        return accept_task(session, task, body.volunteer_id, now=now)
    if body.action == "arrive":
        if not body.volunteer_id:
            raise HTTPException(status_code=400, detail="volunteer_id required")
        try:
            updated = mark_task_arrived(session, task, body.volunteer_id, now=now)
            return {"task_id": updated.id, "status": updated.status}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
    if body.action == "close":
        if not body.outcome:
            raise HTTPException(status_code=400, detail="outcome required")
        try:
            updated = close_task(
                session,
                task,
                outcome=body.outcome,
                actor=body.volunteer_id or "cc_duty_officer",
                now=now,
                notes=body.notes,
            )
            return {"task_id": updated.id, "status": updated.status, "outcome": updated.outcome}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    raise HTTPException(status_code=400, detail=f"Unsupported action: {body.action}")


# ---------------------------------------------------------------------------
# Staff Copilot, Daily Summary & Human-Approved Broadcasts (F6)
# ---------------------------------------------------------------------------
@app.post("/copilot/ask")
def api_copilot_ask(
    body: CopilotAskRequest,
    session: Session = Depends(session_dependency),
):
    return ask_copilot(session, question=body.question, prefer_daytona=body.prefer_daytona)


@app.get("/copilot/summary")
def api_copilot_summary(session: Session = Depends(session_dependency)):
    return generate_daily_summary(session)


@app.get("/broadcasts")
def list_broadcasts(session: Session = Depends(session_dependency)):
    drafts = session.exec(select(BroadcastDraft).order_by(BroadcastDraft.created_at.desc())).all()
    return {"broadcasts": [d.model_dump() for d in drafts]}


@app.post("/broadcasts")
def create_broadcast_draft(
    body: BroadcastCreateRequest,
    session: Session = Depends(session_dependency),
):
    footer = get_rules()["safety_footer"].get(body.language, get_rules()["safety_footer"]["en"])
    text = body.body_text.strip()
    if "995" not in text:
        text = f"{text}\n\n{footer}"
    draft = BroadcastDraft(
        title=body.title,
        target_band=body.target_band,
        block_scope=body.block_scope,
        language=body.language,
        body_text=text,
        status="pending_approval",
    )
    session.add(draft)
    session.commit()
    session.refresh(draft)
    return draft.model_dump()


@app.post("/broadcasts/{draft_id}/approve")
def approve_broadcast(
    draft_id: int,
    body: BroadcastApproveRequest,
    session: Session = Depends(session_dependency),
):
    draft = session.get(BroadcastDraft, draft_id)
    if not draft:
        raise HTTPException(status_code=404, detail="Broadcast draft not found")
    draft.status = "approved" if body.approve else "rejected"
    draft.approved_by = body.approved_by
    draft.approved_at = datetime.now(timezone.utc)
    session.add(draft)
    session.add(
        AuditEvent(
            event_type=f"broadcast_{draft.status}",
            actor=body.approved_by,
            summary=f"Broadcast draft #{draft.id} ('{draft.title}') {draft.status} by {body.approved_by}.",
        )
    )
    session.commit()
    session.refresh(draft)
    return draft.model_dump()


@app.get("/costs")
def get_costs(session: Session = Depends(session_dependency)):
    return summarize_costs(session)


@app.get("/audit")
def list_audit_events(session: Session = Depends(session_dependency)):
    events = session.exec(select(AuditEvent).order_by(AuditEvent.created_at.desc()).limit(50)).all()
    return {"events": [e.model_dump() for e in events]}


@app.post("/replay/run")
def run_replay_endpoint():
    from jobs.replay_heatwave import run_heatwave_replay

    return run_heatwave_replay()


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    """Optional Telegram webhook endpoint (checks secret header when configured)."""
    settings = get_settings()
    if settings.telegram_webhook_secret:
        hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if hdr != settings.telegram_webhook_secret:
            raise HTTPException(status_code=403, detail="Invalid webhook secret")
    if not settings.is_telegram_configured():
        return {"ok": False, "reason": "telegram_unconfigured"}

    from telegram import Update
    from app.messaging.telegram_bot import build_telegram_application

    tg_app = build_telegram_application()
    data = await request.json()
    update = Update.de_json(data, tg_app.bot)
    await tg_app.initialize()
    await tg_app.process_update(update)
    await tg_app.shutdown()
    return {"ok": True}
