"""Pure deterministic alert decision rules driven exclusively by config/rules.yaml.

NON-NEGOTIABLE: No LLM output may ever modify thresholds, timers, or recipient lists.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.config import get_rules
from app.risk.wbgt_forecast import classify_wbgt_band

SGT = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class AlertDecision:
    should_send: bool
    band: str
    action: str  # "none" | "morning_advisory" | "alert"
    lead_time_hours: int
    check_in_required: bool
    copy_caregiver: bool
    volunteer_standby: bool
    suppressed_by_quiet_hours: bool = False
    reason: str = ""


def is_quiet_hours(now: datetime, rules: dict | None = None) -> bool:
    """Return True if local Singapore time falls within configured quiet hours (default 22:00–07:00)."""
    cfg = (rules or get_rules())["quiet_hours"]
    start = int(cfg["start_hour"])
    end = int(cfg["end_hour"])
    dt_sgt = now.astimezone(SGT) if now.tzinfo else now.replace(tzinfo=SGT)
    hour = dt_sgt.hour
    if start > end:
        # Wraps midnight (e.g. 22:00 -> 07:00)
        return hour >= start or hour < end
    return start <= hour < end


def evaluate_alert_decision(
    forecast_wbgt_c: float,
    vulnerability_tier: str,
    now: datetime,
    target_time: datetime,
    opted_out: bool = False,
    rules: dict | None = None,
) -> AlertDecision:
    """Evaluate fixed safety rules for one resident and one forecast hour."""
    cfg = rules or get_rules()
    if opted_out:
        return AlertDecision(
            should_send=False,
            band=classify_wbgt_band(
                forecast_wbgt_c,
                low_max=cfg["wbgt_bands"]["low_max"],
                moderate_max=cfg["wbgt_bands"]["moderate_max"],
            ),
            action="none",
            lead_time_hours=0,
            check_in_required=False,
            copy_caregiver=False,
            volunteer_standby=False,
            reason="resident_opted_out",
        )

    tier = "high" if vulnerability_tier == "high" else "standard"
    band = classify_wbgt_band(
        forecast_wbgt_c,
        low_max=cfg["wbgt_bands"]["low_max"],
        moderate_max=cfg["wbgt_bands"]["moderate_max"],
    )
    policy = cfg["alert_matrix"][band][tier]
    action = policy["action"]
    lead_hours = int(policy["lead_time_hours"])

    if action == "none":
        return AlertDecision(
            should_send=False,
            band=band,
            action="none",
            lead_time_hours=0,
            check_in_required=False,
            copy_caregiver=False,
            volunteer_standby=False,
            reason="below_threshold",
        )

    # Check quiet hours (override allowed ONLY during high-risk events >= 33°C)
    quiet = is_quiet_hours(now, cfg)
    override_high = bool(cfg["quiet_hours"].get("override_on_high_risk", True))
    if quiet and not (band == "high" and override_high):
        return AlertDecision(
            should_send=False,
            band=band,
            action=action,
            lead_time_hours=lead_hours,
            check_in_required=bool(policy["check_in_required"]),
            copy_caregiver=bool(policy["copy_caregiver"]),
            volunteer_standby=bool(policy["volunteer_standby"]),
            suppressed_by_quiet_hours=True,
            reason="quiet_hours",
        )

    # Lead time check: send once target_time is within lead_time_hours from now
    now_utc = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=SGT).astimezone(timezone.utc)
    tgt_utc = target_time.astimezone(timezone.utc) if target_time.tzinfo else target_time.replace(tzinfo=SGT).astimezone(timezone.utc)
    hours_ahead = (tgt_utc - now_utc).total_seconds() / 3600.0

    if action == "morning_advisory":
        # Morning advisory fires between 07:00 and 10:00 SGT for same-day moderate heat
        now_sgt = now_utc.astimezone(SGT)
        within_window = 7 <= now_sgt.hour <= 10 and 0 <= hours_ahead <= 12
        return AlertDecision(
            should_send=within_window,
            band=band,
            action=action,
            lead_time_hours=lead_hours,
            check_in_required=False,
            copy_caregiver=False,
            volunteer_standby=False,
            reason="morning_advisory_window" if within_window else "outside_morning_window",
        )

    # Alert window: send when forecast heat is arriving within lead_time_hours (and not in the past)
    within_lead = -0.25 <= hours_ahead <= lead_hours
    return AlertDecision(
        should_send=within_lead,
        band=band,
        action=action,
        lead_time_hours=lead_hours,
        check_in_required=bool(policy["check_in_required"]),
        copy_caregiver=bool(policy["copy_caregiver"]),
        volunteer_standby=bool(policy["volunteer_standby"]),
        reason="lead_time_triggered" if within_lead else f"not_yet_in_lead_window({hours_ahead:.1f}h>{lead_hours}h)",
    )
