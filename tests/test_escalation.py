"""Full unit coverage for deterministic escalation sequence (F2 -> F5)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import Session, select

from app.db import get_engine, init_db
from app.models import Alert, Task
from app.router.escalation import (
    accept_task,
    close_task,
    mark_task_arrived,
    record_resident_reply,
    run_escalation_tick,
)
from app.seed import seed_database


def _make_session():
    eng = get_engine("sqlite:///:memory:")
    init_db(eng)
    s = Session(eng)
    seed_database(s)
    return s


def _make_alert(session: Session, sent_at: datetime, status: str = "sent", resident_id: str = "R-001") -> Alert:
    alert = Alert(
        resident_id=resident_id,
        block_id="MP-BLK-81",
        target_time=sent_at + timedelta(hours=4),
        forecast_wbgt_c=33.8,
        band="high",
        action="alert",
        language="zh",
        vulnerability_tier="high",
        status=status,
        check_in_required=True,
        sent_at=sent_at,
    )
    session.add(alert)
    session.commit()
    session.refresh(alert)
    return alert


def test_delivery_failure_notifies_caregiver_immediately():
    s = _make_session()
    t0 = datetime(2026, 5, 14, 10, 0, tzinfo=timezone.utc)
    alert = _make_alert(s, t0, status="delivery_failed")

    res = run_escalation_tick(s, now=t0 + timedelta(minutes=1))
    s.refresh(alert)
    assert res.delivery_failed_caregiver_alerts == 1
    assert alert.caregiver_notified is True


def test_full_no_reply_escalation_timeline():
    s = _make_session()
    t0 = datetime(2026, 5, 14, 10, 0, tzinfo=timezone.utc)
    alert = _make_alert(s, t0)

    # At +20m: nothing fires
    r20 = run_escalation_tick(s, now=t0 + timedelta(minutes=20))
    assert r20.reminders_sent == 0 and r20.tasks_dispatched == 0

    # At +30m: reminder + caregiver notification
    r30 = run_escalation_tick(s, now=t0 + timedelta(minutes=30))
    s.refresh(alert)
    assert r30.reminders_sent == 1
    assert alert.reminder_sent is True
    assert alert.caregiver_notified is True
    assert alert.status == "reminded"

    # At +45m: offered to 3 nearest volunteers by home block
    r45 = run_escalation_tick(s, now=t0 + timedelta(minutes=45))
    s.refresh(alert)
    assert r45.tasks_dispatched == 1
    assert alert.status == "escalated"

    task = s.exec(select(Task).where(Task.alert_id == alert.id)).one()
    offered = task.offered_volunteer_ids.split(",")
    assert len(offered) == 3
    # V-03 lives right at MP-BLK-81, so must be included in nearest 3
    assert "V-03" in offered

    # At +59m (14m after offer): duty officer not alerted yet
    r59 = run_escalation_tick(s, now=t0 + timedelta(minutes=59))
    assert r59.duty_officer_alerts == 0

    # At +60m (15m after offer): CC duty officer alerted
    r60 = run_escalation_tick(s, now=t0 + timedelta(minutes=60))
    s.refresh(task)
    assert r60.duty_officer_alerts == 1
    assert task.status == "duty_officer_alerted"


def test_help_button_dispatches_immediately_and_first_accept_locks_task():
    s = _make_session()
    t0 = datetime(2026, 5, 14, 10, 0, tzinfo=timezone.utc)
    alert = _make_alert(s, t0)

    reply_res = record_resident_reply(s, alert, "help", now=t0 + timedelta(minutes=5))
    assert reply_res["status"] == "needs_help"
    task = s.get(Task, reply_res["task_id"])
    assert task is not None

    vols = task.offered_volunteer_ids.split(",")
    acc1 = accept_task(s, task, vols[0], now=t0 + timedelta(minutes=6))
    assert acc1["accepted"] is True
    assert acc1["unit_number"] == "#05-12"
    assert "995" in acc1["safety_footer"]

    # Second volunteer cannot steal the task
    acc2 = accept_task(s, task, vols[1], now=t0 + timedelta(minutes=7))
    assert acc2["accepted"] is False

    # Only accepting volunteer can mark arrived
    with pytest.raises(PermissionError):
        mark_task_arrived(s, task, vols[1], now=t0 + timedelta(minutes=10))
    mark_task_arrived(s, task, vols[0], now=t0 + timedelta(minutes=10))
    assert task.status == "arrived"

    close_task(s, task, outcome="brought_to_cool_place", actor=vols[0], now=t0 + timedelta(minutes=15))
    s.refresh(alert)
    assert task.status == "closed"
    assert task.outcome == "brought_to_cool_place"
    assert alert.status == "closed"


def test_ok_reply_stops_escalation():
    s = _make_session()
    t0 = datetime(2026, 5, 14, 10, 0, tzinfo=timezone.utc)
    alert = _make_alert(s, t0)

    record_resident_reply(s, alert, "ok", now=t0 + timedelta(minutes=8))
    res = run_escalation_tick(s, now=t0 + timedelta(minutes=90))
    assert res.reminders_sent == 0
    assert res.tasks_dispatched == 0
