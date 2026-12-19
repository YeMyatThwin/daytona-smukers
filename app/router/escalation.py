"""Deterministic escalation state machine (F2 -> F5) with injectable clock."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlmodel import Session, select

from app.config import get_rules
from app.ingest.nea_wbgt import haversine_km
from app.models import Alert, AuditEvent, Block, Resident, Task, Volunteer


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def find_nearest_volunteers(
    session: Session,
    block_id: str,
    count: int = 3,
    preferred_language: str | None = None,
) -> list[Volunteer]:
    """Select up to N nearest vetted, available volunteers by REGISTERED home block only."""
    target_block = session.get(Block, block_id)
    if target_block is None:
        return []
    blocks = {b.block_id: b for b in session.exec(select(Block)).all()}
    vols = session.exec(
        select(Volunteer).where(Volunteer.vetted == True, Volunteer.available == True)  # noqa: E712
    ).all()

    def sort_key(v: Volunteer) -> tuple[float, int]:
        vb = blocks.get(v.block_id)
        dist = haversine_km(target_block.lat, target_block.lon, vb.lat, vb.lon) if vb else 999.0
        lang_bonus = 0 if (preferred_language and preferred_language in v.languages.split(",")) else 1
        return (round(dist, 3), lang_bonus)

    return sorted(vols, key=sort_key)[:count]


def create_volunteer_task(
    session: Session,
    alert: Alert,
    now: datetime,
    reason: str = "no_reply_45m",
    rules: dict | None = None,
) -> Task:
    """Create (or return existing open) volunteer task offered to up to 3 nearest volunteers."""
    existing = session.exec(select(Task).where(Task.alert_id == alert.id)).first()
    if existing:
        return existing

    esc_cfg = (rules or get_rules())["escalation"]
    resident = session.get(Resident, alert.resident_id)
    nearest = find_nearest_volunteers(
        session,
        block_id=alert.block_id,
        count=int(esc_cfg["volunteer_offer_count"]),
        preferred_language=resident.language if resident else None,
    )
    offered_ids = ",".join(v.volunteer_id for v in nearest)
    task = Task(
        alert_id=alert.id,
        resident_id=alert.resident_id,
        block_id=alert.block_id,
        offered_volunteer_ids=offered_ids,
        status="offered" if nearest else "duty_officer_alerted",
        notes=f"Escalated: {reason}. If this is an emergency, call 995.",
        created_at=now,
        duty_officer_alerted_at=now if not nearest else None,
    )
    if alert.status != "needs_help":
        alert.status = "escalated"
    alert.caregiver_notified = True
    session.add(task)
    session.add(alert)
    session.add(
        AuditEvent(
            event_type="task_offered" if nearest else "duty_officer_alerted",
            actor="escalation_engine",
            block_id=alert.block_id,
            summary=(
                f"Alert #{alert.id} escalated ({reason}); offered to {len(nearest)} nearest volunteer(s): {offered_ids}"
                if nearest
                else f"Alert #{alert.id} escalated ({reason}); no volunteers available — CC duty officer alerted."
            ),
            created_at=now,
        )
    )
    session.commit()
    session.refresh(task)
    return task


def record_resident_reply(
    session: Session,
    alert: Alert,
    reply: str,
    now: datetime,
    rules: dict | None = None,
) -> dict:
    """Handle resident Telegram button tap ('ok' or 'help')."""
    normalized = reply.strip().lower()
    alert.replied_at = now
    alert.reply_raw = normalized

    if normalized in {"ok", "im_ok", "1", "safe"}:
        alert.status = "replied_ok"
        session.add(alert)
        session.add(
            AuditEvent(
                event_type="resident_reply_ok",
                actor=alert.resident_id,
                block_id=alert.block_id,
                summary=f"Alert #{alert.id}: resident replied I'm OK.",
                created_at=now,
            )
        )
        session.commit()
        return {"alert_id": alert.id, "status": alert.status, "task_id": None}

    if normalized in {"help", "need_help", "2"}:
        alert.status = "needs_help"
        session.add(alert)
        session.commit()
        task = create_volunteer_task(session, alert, now=now, reason="resident_tapped_help", rules=rules)
        return {"alert_id": alert.id, "status": alert.status, "task_id": task.id}

    raise ValueError(f"Unsupported reply value: {reply!r}. Expected 'ok' or 'help'.")


def accept_task(
    session: Session,
    task: Task,
    volunteer_id: str,
    now: datetime,
) -> dict:
    """First vetted volunteer to accept wins the task and receives unit number access."""
    if task.status != "offered" or task.accepted_volunteer_id is not None:
        return {"accepted": False, "reason": f"task_already_{task.status}", "task_id": task.id}

    volunteer = session.get(Volunteer, volunteer_id)
    if volunteer is None or not volunteer.vetted:
        return {"accepted": False, "reason": "volunteer_not_vetted", "task_id": task.id}

    task.accepted_volunteer_id = volunteer_id
    task.status = "accepted"
    task.accepted_at = now
    session.add(task)

    resident = session.get(Resident, task.resident_id)
    session.add(
        AuditEvent(
            event_type="task_accepted",
            actor=volunteer_id,
            block_id=task.block_id,
            summary=f"Task #{task.id} accepted by {volunteer_id} for {task.block_id}.",
            created_at=now,
        )
    )
    session.commit()
    return {
        "accepted": True,
        "task_id": task.id,
        "status": task.status,
        "volunteer_id": volunteer_id,
        # Strictly scoped to the accepting vetted volunteer only!
        "resident_display_name": resident.display_name if resident else "Resident",
        "block_id": task.block_id,
        "unit_number": resident.unit_number if resident else None,
        "safety_footer": "If this is an emergency, call 995.",
    }


def mark_task_arrived(session: Session, task: Task, volunteer_id: str, now: datetime) -> Task:
    if task.accepted_volunteer_id != volunteer_id:
        raise PermissionError("Only the accepting volunteer can mark arrival.")
    task.status = "arrived"
    task.arrived_at = now
    session.add(task)
    session.add(
        AuditEvent(
            event_type="task_arrived",
            actor=volunteer_id,
            block_id=task.block_id,
            summary=f"Volunteer {volunteer_id} arrived for Task #{task.id}.",
            created_at=now,
        )
    )
    session.commit()
    return task


def close_task(
    session: Session,
    task: Task,
    outcome: str,
    actor: str,
    now: datetime,
    notes: str = "",
) -> Task:
    allowed = {"ok", "brought_to_cool_place", "called_995"}
    if outcome not in allowed:
        raise ValueError(f"Invalid outcome {outcome!r}. Must be one of {sorted(allowed)}.")
    task.status = "closed"
    task.outcome = outcome
    task.closed_at = now
    if notes:
        task.notes = f"{task.notes} | {notes}".strip(" |")
    session.add(task)

    alert = session.get(Alert, task.alert_id)
    if alert:
        alert.status = "closed"
        session.add(alert)

    session.add(
        AuditEvent(
            event_type="task_closed",
            actor=actor,
            block_id=task.block_id,
            summary=f"Task #{task.id} closed with outcome '{outcome}' by {actor}.",
            created_at=now,
        )
    )
    session.commit()
    return task


@dataclass
class EscalationTickResult:
    delivery_failed_caregiver_alerts: int = 0
    reminders_sent: int = 0
    tasks_dispatched: int = 0
    duty_officer_alerts: int = 0
    delivery_failed_alert_ids: list[int] = field(default_factory=list)
    reminded_alert_ids: list[int] = field(default_factory=list)
    dispatched_task_ids: list[int] = field(default_factory=list)
    duty_officer_task_ids: list[int] = field(default_factory=list)


def run_escalation_tick(
    session: Session,
    now: datetime,
    rules: dict | None = None,
) -> EscalationTickResult:
    """Advance all open alerts and volunteer tasks according to fixed timers in rules.yaml."""
    cfg = (rules or get_rules())["escalation"]
    now_utc = _to_utc(now)
    reminder_delta = timedelta(minutes=int(cfg["reminder_after_minutes"]))
    dispatch_delta = timedelta(minutes=int(cfg["volunteer_dispatch_after_minutes"]))
    officer_delta = timedelta(minutes=int(cfg["duty_officer_alert_after_minutes"]))

    res = EscalationTickResult()

    # 1. Check alerts needing delivery-failure caregiver notification, 30m reminder, or 45m dispatch
    open_alerts = session.exec(
        select(Alert).where(
            Alert.check_in_required == True,  # noqa: E712
            Alert.status.in_(["sent", "delivery_failed", "reminded"]),
        )
    ).all()

    for alert in open_alerts:
        sent_utc = _to_utc(alert.sent_at)
        elapsed = now_utc - sent_utc

        if alert.status == "delivery_failed" and not alert.caregiver_notified:
            alert.caregiver_notified = True
            session.add(alert)
            session.add(
                AuditEvent(
                    event_type="caregiver_delivery_fallback",
                    actor="escalation_engine",
                    block_id=alert.block_id,
                    summary=f"Alert #{alert.id} failed Telegram delivery — caregiver notified.",
                    created_at=now,
                )
            )
            res.delivery_failed_caregiver_alerts += 1
            if alert.id is not None:
                res.delivery_failed_alert_ids.append(alert.id)
            session.commit()
            continue

        if alert.status in {"sent", "reminded"} and elapsed >= dispatch_delta:
            task = create_volunteer_task(session, alert, now=now, reason="no_reply_45m", rules=rules)
            res.tasks_dispatched += 1
            if task.id is not None:
                res.dispatched_task_ids.append(task.id)
            continue

        if alert.status == "sent" and elapsed >= reminder_delta and not alert.reminder_sent:
            alert.reminder_sent = True
            alert.reminded_at = now
            alert.caregiver_notified = True
            alert.status = "reminded"
            session.add(alert)
            session.add(
                AuditEvent(
                    event_type="alert_reminded_caregiver_notified",
                    actor="escalation_engine",
                    block_id=alert.block_id,
                    summary=f"Alert #{alert.id} no reply at 30m — reminder sent & caregiver notified.",
                    created_at=now,
                )
            )
            session.commit()
            res.reminders_sent += 1
            if alert.id is not None:
                res.reminded_alert_ids.append(alert.id)

    # 2. Check offered tasks with no volunteer acceptance within 15 minutes
    offered_tasks = session.exec(select(Task).where(Task.status == "offered")).all()
    for task in offered_tasks:
        created_utc = _to_utc(task.created_at)
        if (now_utc - created_utc) >= officer_delta:
            task.status = "duty_officer_alerted"
            task.duty_officer_alerted_at = now
            session.add(task)
            session.add(
                AuditEvent(
                    event_type="duty_officer_alerted",
                    actor="escalation_engine",
                    block_id=task.block_id,
                    summary=f"Task #{task.id} unaccepted after 15m — CC duty officer alerted to call or visit.",
                    created_at=now,
                )
            )
            session.commit()
            res.duty_officer_alerts += 1
            if task.id is not None:
                res.duty_officer_task_ids.append(task.id)

    return res
