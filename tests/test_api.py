"""API integration tests using TestClient and isolated SQLite DB (zero paid calls)."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

SGT = timezone(timedelta(hours=8))


def test_api_end_to_end_flow(tmp_path, monkeypatch):
    test_db = tmp_path / "test_heatwave.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{test_db}")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "")
    monkeypatch.setenv("DAYTONA_API_KEY", "")

    from app.config import get_settings
    import app.db as db_mod
    import app.main as main_mod

    get_settings.cache_clear()
    db_mod._engine = None

    with TestClient(main_mod.app) as client:
        # Health & risk
        h = client.get("/health")
        assert h.status_code == 200
        assert h.json()["status"] == "ok"

        risk = client.get("/risk")
        assert risk.status_code == 200
        blocks = risk.json()["blocks"]
        assert len(blocks) == 12
        # Verify zero unit numbers leak into /risk
        assert "#05-12" not in risk.text

        # Trigger deterministic alerts (no AI spend)
        sim_time = datetime(2026, 5, 14, 10, 0, tzinfo=SGT).isoformat()
        trig = client.post(
            "/alerts/trigger",
            json={"simulated_time_iso": sim_time, "force_hot_peak_c": 35.0, "use_ai_writer": False},
        )
        assert trig.status_code == 200
        assert trig.json()["alerts_created"] >= 1
        first_alert_id = trig.json()["alert_ids"][0]

        # Reply "help" -> creates task immediately
        rep = client.post(f"/alerts/{first_alert_id}/reply", json={"reply": "help"})
        assert rep.status_code == 200
        task_id = rep.json()["task_id"]
        assert task_id is not None

        tasks = client.get("/tasks").json()["tasks"]
        first_vol = tasks[0]["offered_volunteer_ids"][0]
        acc = client.post(f"/tasks/{task_id}/action", json={"action": "accept", "volunteer_id": first_vol})
        assert acc.status_code == 200
        assert acc.json()["accepted"] is True

        # Close task
        cl = client.post(
            f"/tasks/{task_id}/action",
            json={"action": "close", "volunteer_id": first_vol, "outcome": "ok"},
        )
        assert cl.status_code == 200
        assert cl.json()["outcome"] == "ok"

        # Copilot + draft broadcast requiring human approval
        cop = client.post(
            "/copilot/ask",
            json={"question": "Which blocks have the most non-replies today? Draft a broadcast.", "prefer_daytona": False},
        )
        assert cop.status_code == 200
        assert "SELECT" in cop.json()["sql"].upper()
        draft_id = cop.json()["draft_broadcast_id"]
        assert draft_id is not None

        app_res = client.post(f"/broadcasts/{draft_id}/approve", json={"approved_by": "Duty Officer Tan", "approve": True})
        assert app_res.status_code == 200
        assert app_res.json()["status"] == "approved"

        # Replay endpoint
        rep_run = client.post("/replay/run")
        assert rep_run.status_code == 200
        assert rep_run.json()["peak_wbgt_c"] >= 33.0
