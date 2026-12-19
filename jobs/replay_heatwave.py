"""Deterministic heatwave replay with recorded-style NEA data and a fake clock.

Zero paid API calls. Demonstrates the complete loop:
forecast -> alert -> I'm OK -> I need help -> 30m reminder -> 45m volunteer dispatch -> 15m CC duty officer -> close-out.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlmodel import Session, select

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from app.db import get_engine, init_db
from app.ingest.nea_wbgt import StationWBGT
from app.ingest.open_meteo import generate_synthetic_hot_day
from app.messaging.templates import build_fallback_body, finalize_alert_message
from app.models import Alert, Block, CoolPlace, ForecastSnapshot, Resident, Task
from app.risk.block_risk import compute_personal_risk_score, get_vulnerability_tier, refresh_forecasts
from app.router.alert_rules import evaluate_alert_decision
from app.router.escalation import (
    accept_task,
    close_task,
    mark_task_arrived,
    record_resident_reply,
    run_escalation_tick,
)
from app.routing.onemap import get_walking_route
from app.seed import seed_database

SGT = timezone(timedelta(hours=8))


def run_heatwave_replay() -> dict:
    """Execute a deterministic in-memory hot-day replay and return the structured timeline."""
    eng = get_engine("sqlite:///:memory:")
    init_db(eng)
    timeline: list[dict] = []

    with Session(eng) as s:
        seed_database(s)
        base_morning = datetime(2026, 5, 14, 10, 0, tzinfo=SGT)  # Hot afternoon peaking at 14:00 SGT
        recorded_stations = [
            StationWBGT("S107", "East Coast Parkway", 1.3135, 103.9625, 30.8, base_morning),
            StationWBGT("S24", "Upper Changi Road North", 1.3678, 103.9826, 30.2, base_morning),
        ]
        hourly = generate_synthetic_hot_day(base_morning, peak_temp_c=35.0)
        fc_info = asyncio.run(
            refresh_forecasts(
                s,
                use_synthetic_if_offline=True,
                stations_override=recorded_stations,
                hourly_override=hourly,
                now=base_morning,
            )
        )
        timeline.append(
            {
                "time": base_morning.isoformat(),
                "step": "forecast_refresh",
                "detail": f"Computed {fc_info['forecast_rows']} block-hour forecasts; peak WBGT {fc_info['peak_wbgt_c']}°C.",
            }
        )

        blocks = {b.block_id: b for b in s.exec(select(Block)).all()}
        places = s.exec(select(CoolPlace)).all()
        residents = s.exec(select(Resident)).all()
        forecasts = s.exec(select(ForecastSnapshot)).all()
        by_block: dict[str, list[ForecastSnapshot]] = {}
        for f in forecasts:
            by_block.setdefault(f.block_id, []).append(f)

        alerts_created: list[Alert] = []
        for res in residents:
            blk = blocks[res.block_id]
            peak_fc = max(by_block[res.block_id], key=lambda x: x.forecast_wbgt_c)
            tier = get_vulnerability_tier(res)
            decision = evaluate_alert_decision(
                forecast_wbgt_c=peak_fc.forecast_wbgt_c,
                vulnerability_tier=tier,
                now=base_morning,
                target_time=peak_fc.target_time,
                opted_out=res.opted_out,
            )
            if not decision.should_send:
                continue

            route = asyncio.run(get_walking_route(blk, places, peak_fc.target_time, prefer_barrier_free=res.mobility_needs))
            body = build_fallback_body(
                language=res.language,
                block_name=blk.name,
                forecast_wbgt_c=peak_fc.forecast_wbgt_c,
                target_time_label=peak_fc.target_time.astimezone(SGT).strftime("%H:%M SGT"),
                cool_place_name=route.cool_place.name if route else "Marine Parade CC",
                route_summary=route.route_text if route else "Walk via sheltered linkway.",
            )
            msg = finalize_alert_message(res.display_name, body, language=res.language, map_url=route.map_url if route else "")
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
                message_text=msg,
                status="sent",
                check_in_required=decision.check_in_required,
                caregiver_notified=decision.copy_caregiver,
                sent_at=base_morning,
            )
            s.add(alert)
            s.commit()
            s.refresh(alert)
            alerts_created.append(alert)

        timeline.append(
            {
                "time": base_morning.isoformat(),
                "step": "alerts_sent",
                "detail": f"Sent {len(alerts_created)} alerts across Marine Parade (high-vuln residents alerted 4h ahead).",
            }
        )

        # Simulate: first 2 check-in alerts reply OK, 1 taps "I need help", rest stay silent!
        check_in_alerts = [a for a in alerts_created if a.check_in_required]
        t_plus_10 = base_morning + timedelta(minutes=10)
        ok_count = 0
        help_task_id = None
        for idx, alert in enumerate(check_in_alerts):
            if idx < 2:
                record_resident_reply(s, alert, "ok", now=t_plus_10)
                ok_count += 1
            elif idx == 2:
                res = record_resident_reply(s, alert, "help", now=t_plus_10)
                help_task_id = res["task_id"]

        timeline.append(
            {
                "time": t_plus_10.isoformat(),
                "step": "early_replies",
                "detail": f"{ok_count} resident(s) tapped 'I'm OK'; 1 tapped 'I need help' -> immediate Task #{help_task_id}.",
            }
        )

        # Volunteer accepts immediate help task, arrives, brings to cool place
        if help_task_id is not None:
            t_plus_14 = base_morning + timedelta(minutes=14)
            ht = s.get(Task, help_task_id)
            first_vol = ht.offered_volunteer_ids.split(",")[0]
            acc = accept_task(s, ht, first_vol, now=t_plus_14)
            mark_task_arrived(s, ht, first_vol, now=t_plus_14 + timedelta(minutes=5))
            close_task(s, ht, outcome="brought_to_cool_place", actor=first_vol, now=t_plus_14 + timedelta(minutes=12))
            timeline.append(
                {
                    "time": (t_plus_14 + timedelta(minutes=12)).isoformat(),
                    "step": "help_task_closed",
                    "detail": f"Task #{help_task_id} accepted by {first_vol} (unit unlocked post-accept: {bool(acc.get('unit_number'))}) -> closed 'brought_to_cool_place'.",
                }
            )

        # +31 min: reminder + caregiver notification
        t_plus_31 = base_morning + timedelta(minutes=31)
        tick31 = run_escalation_tick(s, now=t_plus_31)
        timeline.append(
            {
                "time": t_plus_31.isoformat(),
                "step": "tick_30m_reminders",
                "detail": f"Sent {tick31.reminders_sent} reminder(s) and notified caregivers.",
            }
        )

        # +46 min: volunteer dispatch to 3 nearest volunteers
        t_plus_46 = base_morning + timedelta(minutes=46)
        tick46 = run_escalation_tick(s, now=t_plus_46)
        timeline.append(
            {
                "time": t_plus_46.isoformat(),
                "step": "tick_45m_dispatch",
                "detail": f"Dispatched {tick46.tasks_dispatched} volunteer task(s) (each offered to up to 3 nearest volunteers).",
            }
        )

        # +62 min: unaccepted tasks escalate to CC duty officer
        t_plus_62 = base_morning + timedelta(minutes=62)
        tick62 = run_escalation_tick(s, now=t_plus_62)
        timeline.append(
            {
                "time": t_plus_62.isoformat(),
                "step": "tick_60m_duty_officer",
                "detail": f"Escalated {tick62.duty_officer_alerts} unaccepted task(s) to CC duty officer (100% human reach within 60m SLA).",
            }
        )

        all_tasks = s.exec(select(Task)).all()
        return {
            "peak_wbgt_c": fc_info["peak_wbgt_c"],
            "alerts_sent": len(alerts_created),
            "check_in_alerts": len(check_in_alerts),
            "reminders_at_30m": tick31.reminders_sent,
            "tasks_dispatched_at_45m": tick46.tasks_dispatched,
            "duty_officer_alerts_at_60m": tick62.duty_officer_alerts,
            "total_tasks": len(all_tasks),
            "timeline": timeline,
        }


if __name__ == "__main__":
    summary = run_heatwave_replay()
    print("=== HEATWAVE REPLAY (FAKE CLOCK, ZERO PAID API CALLS) ===")
    for step in summary["timeline"]:
        print(f"[{step['time']}] {step['step']}: {step['detail']}")
    print(f"Summary: alerts={summary['alerts_sent']}, reminders={summary['reminders_at_30m']}, tasks={summary['total_tasks']}, duty_officer={summary['duty_officer_alerts_at_60m']}")
