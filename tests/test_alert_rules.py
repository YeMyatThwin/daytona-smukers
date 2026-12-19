"""Full unit coverage for deterministic safety rules: WBGT bands, lead times, quiet hours."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.router.alert_rules import evaluate_alert_decision, is_quiet_hours

SGT = timezone(timedelta(hours=8))


def test_quiet_hours_boundaries():
    assert is_quiet_hours(datetime(2026, 5, 14, 22, 0, tzinfo=SGT)) is True
    assert is_quiet_hours(datetime(2026, 5, 14, 23, 59, tzinfo=SGT)) is True
    assert is_quiet_hours(datetime(2026, 5, 14, 0, 0, tzinfo=SGT)) is True
    assert is_quiet_hours(datetime(2026, 5, 14, 6, 59, tzinfo=SGT)) is True
    assert is_quiet_hours(datetime(2026, 5, 14, 7, 0, tzinfo=SGT)) is False
    assert is_quiet_hours(datetime(2026, 5, 14, 14, 0, tzinfo=SGT)) is False
    assert is_quiet_hours(datetime(2026, 5, 14, 21, 59, tzinfo=SGT)) is False


@pytest.mark.parametrize("tier", ["standard", "high"])
def test_below_31_never_alerts(tier):
    now = datetime(2026, 5, 14, 10, 0, tzinfo=SGT)
    target = now + timedelta(hours=1)
    dec = evaluate_alert_decision(30.9, tier, now, target)
    assert dec.band == "low"
    assert dec.should_send is False
    assert dec.action == "none"


def test_moderate_band_standard_morning_advisory():
    morning = datetime(2026, 5, 14, 8, 0, tzinfo=SGT)
    afternoon = datetime(2026, 5, 14, 14, 0, tzinfo=SGT)
    dec = evaluate_alert_decision(32.0, "standard", morning, afternoon)
    assert dec.band == "moderate"
    assert dec.action == "morning_advisory"
    assert dec.check_in_required is False
    assert dec.should_send is True

    late = datetime(2026, 5, 14, 12, 0, tzinfo=SGT)
    dec_late = evaluate_alert_decision(32.0, "standard", late, afternoon)
    assert dec_late.should_send is False


def test_moderate_band_high_vulnerability_2h_ahead_with_checkin():
    target = datetime(2026, 5, 14, 14, 0, tzinfo=SGT)
    # 3h ahead: too early for 2h lead time
    d_early = evaluate_alert_decision(32.2, "high", target - timedelta(hours=3), target)
    assert d_early.should_send is False
    assert d_early.lead_time_hours == 2

    # 2h ahead: fires check-in alert
    d_on_time = evaluate_alert_decision(32.2, "high", target - timedelta(hours=2), target)
    assert d_on_time.should_send is True
    assert d_on_time.action == "alert"
    assert d_on_time.check_in_required is True
    assert d_on_time.copy_caregiver is False


def test_high_band_standard_2h_and_high_vuln_4h_with_caregiver_standby():
    target = datetime(2026, 5, 14, 14, 0, tzinfo=SGT)
    # Standard resident at 3h ahead: not yet
    assert evaluate_alert_decision(33.5, "standard", target - timedelta(hours=3), target).should_send is False
    # Standard resident at 2h ahead: fires
    std = evaluate_alert_decision(33.5, "standard", target - timedelta(hours=2), target)
    assert std.should_send is True
    assert std.check_in_required is True
    assert std.copy_caregiver is False

    # High-vulnerability resident at 4h ahead: fires with caregiver copied & volunteer standby
    hv = evaluate_alert_decision(33.5, "high", target - timedelta(hours=4), target)
    assert hv.should_send is True
    assert hv.lead_time_hours == 4
    assert hv.copy_caregiver is True
    assert hv.volunteer_standby is True


def test_quiet_hours_suppress_moderate_but_override_high_risk():
    late_night = datetime(2026, 5, 14, 23, 0, tzinfo=SGT)
    target = late_night + timedelta(hours=1)

    mod = evaluate_alert_decision(32.0, "high", late_night, target)
    assert mod.should_send is False
    assert mod.suppressed_by_quiet_hours is True

    high = evaluate_alert_decision(33.6, "high", late_night, target)
    assert high.should_send is True
    assert high.suppressed_by_quiet_hours is False


def test_opted_out_resident_never_messaged():
    now = datetime(2026, 5, 14, 10, 0, tzinfo=SGT)
    dec = evaluate_alert_decision(35.0, "high", now, now + timedelta(hours=2), opted_out=True)
    assert dec.should_send is False
    assert dec.reason == "resident_opted_out"
