"""End-to-end replay test using recorded-style NEA data and fake clock (zero paid calls)."""
from __future__ import annotations

from jobs.replay_heatwave import run_heatwave_replay


def test_heatwave_replay_end_to_end():
    result = run_heatwave_replay()
    assert result["peak_wbgt_c"] >= 33.0
    assert result["alerts_sent"] >= 1
    assert result["reminders_at_30m"] >= 1
    assert result["tasks_dispatched_at_45m"] >= 1
    assert result["duty_officer_alerts_at_60m"] >= 1
    assert len(result["timeline"]) == 7
