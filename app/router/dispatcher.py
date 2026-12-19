"""Unified alert dispatch cycle shared by FastAPI /alerts/trigger and the 15-minute scheduler.

Handles:
- Deterministic rule evaluation from config/rules.yaml
- Same-day per-resident alert deduplication (no double-spam)
- OneMap walking route lookup
- Block-only LLM alert prose + post-LLM greeting & 995 footer
- Optional EN/ZH/MS voice note TTS
- Live Telegram dispatch with caregiver-only enrolment fallback, delivery_failed -> caregiver alert,
  and high-risk caregiver copy
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlmodel import Session, select

from app.ai.tts import generate_voice_note
from app.ai.writer import BlockAlertFacts, compose_resident_alert
from app.config import get_settings
from app.messaging.telegram_bot import send_caregiver_alert, send_telegram_alert
from app.messaging.templates import build_fallback_body, finalize_alert_message
from app.models import Alert, AuditEvent, Block, Caregiver, CoolPlace, ForecastSnapshot, Resident
from app.risk.block_risk import compute_personal_risk_score, get_vulnerability_tier
from app.router.alert_rules import evaluate_alert_decision
from app.routing.onemap import get_walking_route

SGT = timezone(timedelta(hours=8))


def _already_alerted_for_day(session: Session, resident_id: str, target_time: datetime, band: str) -> bool:
    """Prevent duplicate alerts for the same resident on the same Singapore calendar day & band (or higher)."""
    target_day = target_time.astimezone(SGT).date()
    existing = session.exec(
        select(Alert).where(
            Alert.resident_id == resident_id,
            Alert.status != "closed",
        )
    ).all()
    for a in existing:
        a_day = a.target_time.astimezone(SGT).date() if a.target_time.tzinfo else a.target_time.replace(tzinfo=SGT).date()
        if a_day == target_day:
            # Don't re-alert same band or downgrade from high to moderate
            if a.band == band or a.band == "high":
                return True
    return False


async def run_alert_cycle(
    session: Session,
    now: datetime,
    use_ai_writer: bool = True,
    generate_tts: bool = False,
    dedupe: bool = True,
    send_fn=None,
    caregiver_send_fn=None,
) -> dict:
    """Evaluate all non-opted-out residents against current forecasts and dispatch alerts."""
    settings = get_settings()
    telegram_live = settings.is_telegram_configured() or (send_fn is not None)
    actual_send = send_fn or send_telegram_alert
    actual_caregiver_send = caregiver_send_fn or send_caregiver_alert

    blocks = {b.block_id: b for b in session.exec(select(Block)).all()}
    places = session.exec(select(CoolPlace)).all()
    residents = session.exec(select(Resident).where(Resident.opted_out == False)).all()  # noqa: E712
    forecasts = session.exec(select(ForecastSnapshot)).all()

    by_block: dict[str, list[ForecastSnapshot]] = {}
    for f in forecasts:
        by_block.setdefault(f.block_id, []).append(f)

    created: list[int] = []
    skipped_quiet = 0
    skipped_below = 0
    skipped_duplicate = 0
    telegram_sent = 0
    delivery_failed = 0
    caregiver_copies = 0

    for res in residents:
        block = blocks.get(res.block_id)
        if not block:
            continue
        b_fc = by_block.get(res.block_id, [])
        if not b_fc:
            continue
        peak_fc = max(b_fc, key=lambda x: x.forecast_wbgt_c)
        tier = get_vulnerability_tier(res)
        decision = evaluate_alert_decision(
            forecast_wbgt_c=peak_fc.forecast_wbgt_c,
            vulnerability_tier=tier,
            now=now,
            target_time=peak_fc.target_time,
            opted_out=res.opted_out,
        )
        if decision.suppressed_by_quiet_hours:
            skipped_quiet += 1
            continue
        if not decision.should_send:
            skipped_below += 1
            continue
        if dedupe and _already_alerted_for_day(session, res.resident_id, peak_fc.target_time, decision.band):
            skipped_duplicate += 1
            continue

        route = await get_walking_route(
            block=block,
            places=places,
            arrival_time=peak_fc.target_time,
            prefer_barrier_free=res.mobility_needs,
        )
        target_label = peak_fc.target_time.astimezone(SGT).strftime("%H:%M SGT")
        facts = BlockAlertFacts(
            block_name=block.name,
            band=decision.band,
            forecast_wbgt_c=peak_fc.forecast_wbgt_c,
            target_time_label=target_label,
            cool_place_name=route.cool_place.name if route else "Nearest Community Club",
            route_summary=route.route_text if route else "Follow sheltered walkways to nearest CC.",
            language=res.language,
        )
        if use_ai_writer:
            msg_text, _fb = compose_resident_alert(
                session=session,
                resident_display_name=res.display_name,
                facts=facts,
                map_url=route.map_url if route else "",
            )
        else:
            fb_body = build_fallback_body(
                language=res.language,
                block_name=facts.block_name,
                forecast_wbgt_c=facts.forecast_wbgt_c,
                target_time_label=facts.target_time_label,
                cool_place_name=facts.cool_place_name,
                route_summary=facts.route_summary,
            )
            msg_text = finalize_alert_message(
                resident_display_name=res.display_name,
                body_text=fb_body,
                language=res.language,
                map_url=route.map_url if route else "",
            )

        voice_path: Path | None = None
        if generate_tts:
            try:
                voice_path = generate_voice_note(session, msg_text, language=res.language, alert_id=res.resident_id)
            except Exception:
                voice_path = None

        alert = Alert(
            resident_id=res.resident_id,
            block_id=res.block_id,
            target_time=peak_fc.target_time,
            forecast_wbgt_c=peak_fc.forecast_wbgt_c,
            band=decision.band,
            action=decision.action,
            language=res.language,
            vulnerability_tier=tier,
            personal_risk_score=compute_personal_risk_score(peak_fc.forecast_wbgt_c, res),
            cool_place_id=route.cool_place.place_id if route else None,
            route_text=route.route_text if route else "",
            route_url=route.map_url if route else "",
            message_text=msg_text,
            voice_note_path=str(voice_path) if voice_path else None,
            status="sent",
            check_in_required=decision.check_in_required,
            caregiver_notified=decision.copy_caregiver,
            delivery_channel="telegram" if telegram_live else "demo_simulated",
            sent_at=now,
        )
        session.add(alert)
        session.commit()
        session.refresh(alert)

        if telegram_live:
            caregiver = session.get(Caregiver, res.caregiver_id) if res.caregiver_id else None
            if res.telegram_chat_id:
                ok = await actual_send(
                    chat_id=res.telegram_chat_id,
                    alert_id=alert.id,
                    text=msg_text,
                    language=res.language,
                    voice_note_path=voice_path,
                    with_buttons=decision.check_in_required,
                )
                if ok:
                    telegram_sent += 1
                    if decision.copy_caregiver:
                        if await actual_caregiver_send(session, res, alert, reason="High-risk heat alert copy (4h ahead)"):
                            caregiver_copies += 1
                else:
                    alert.status = "delivery_failed"
                    alert.caregiver_notified = True
                    delivery_failed += 1
                    session.add(alert)
                    session.add(
                        AuditEvent(
                            event_type="telegram_delivery_failed",
                            actor="alert_router",
                            block_id=res.block_id,
                            summary=f"Alert #{alert.id} failed Telegram delivery — caregiver notified.",
                            created_at=now,
                        )
                    )
                    session.commit()
                    if await actual_caregiver_send(session, res, alert, reason="Resident Telegram delivery failed / bot blocked"):
                        caregiver_copies += 1
            elif caregiver and caregiver.telegram_chat_id:
                # PRD: "Residents who can't use Telegram are enrolled through a caregiver's account."
                alert.delivery_channel = "telegram_caregiver"
                alert.caregiver_notified = True
                ok = await actual_send(
                    chat_id=caregiver.telegram_chat_id,
                    alert_id=alert.id,
                    text=f"[Via Caregiver Account — {caregiver.display_name}]\n\n{msg_text}",
                    language=res.language,
                    voice_note_path=voice_path,
                    with_buttons=decision.check_in_required,
                )
                if ok:
                    telegram_sent += 1
                    caregiver_copies += 1
                else:
                    alert.status = "delivery_failed"
                    delivery_failed += 1
                session.add(alert)
                session.commit()

        created.append(alert.id)

    session.add(
        AuditEvent(
            event_type="alerts_triggered",
            actor="alert_router",
            summary=(
                f"Triggered {len(created)} alert(s) "
                f"(quiet={skipped_quiet}, below_or_window={skipped_below}, deduped={skipped_duplicate}, "
                f"tg_sent={telegram_sent}, failed={delivery_failed})."
            ),
            created_at=now,
        )
    )
    session.commit()
    return {
        "alerts_created": len(created),
        "alert_ids": created,
        "skipped_quiet_hours": skipped_quiet,
        "skipped_below_or_window": skipped_below,
        "skipped_duplicate": skipped_duplicate,
        "telegram_sent": telegram_sent,
        "delivery_failed": delivery_failed,
        "caregiver_copies": caregiver_copies,
        "evaluated_at": now.isoformat(),
    }
