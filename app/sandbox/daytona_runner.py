"""Daytona v2 sandbox wrapper enforcing 1 vCPU / 1 GiB, auto-stop, and guaranteed delete."""
from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from app.config import get_settings


def _build_daytona_client():
    from daytona import Daytona, DaytonaConfig

    settings = get_settings()
    if not settings.is_daytona_configured():
        raise RuntimeError("DAYTONA_API_KEY is not configured in .env")
    return Daytona(DaytonaConfig(api_key=settings.daytona_api_key))


def run_sql_in_daytona(snapshot_db_path: Path, sql_query: str) -> dict[str, Any]:
    """Upload anonymised SQLite snapshot into an isolated 1c/1GiB Daytona v2 sandbox, run read-only SQL, and delete."""
    from daytona.v2 import Resources

    settings = get_settings()
    client = _build_daytona_client()
    sandbox = None
    try:
        sandbox = client.v2.create(
            "python:3.12-slim",
            name="heatwave-copilot-query",
            resources=Resources(
                cpu=float(settings.daytona_default_cpu),
                memory=float(settings.daytona_default_memory_gib),
            ),
            lifecycle_policy={
                "idle_expiry_seconds": int(settings.daytona_auto_stop_minutes) * 60,
                "on_idle_timeout": "stop",
            },
        )
        db_b64 = base64.b64encode(snapshot_db_path.read_bytes()).decode("ascii")
        sql_b64 = base64.b64encode(sql_query.encode("utf-8")).decode("ascii")
        script = f"""
import base64, json, sqlite3, tempfile
from pathlib import Path

db_bytes = base64.b64decode({db_b64!r})
sql = base64.b64decode({sql_b64!r}).decode("utf-8")
p = Path(tempfile.gettempdir()) / "copilot_anon.db"
p.write_bytes(db_bytes)
conn = sqlite3.connect(f"file:{{p}}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
cur = conn.execute(sql)
rows = [dict(r) for r in cur.fetchmany(100)]
conn.close()
print(json.dumps({{"rows": rows}}))
"""
        result = sandbox.run_code(script)
        stdout = getattr(result, "stdout", None) or getattr(result, "result", "") or ""
        payload = json.loads(stdout.strip().splitlines()[-1])
        return {
            "sandbox_id": getattr(sandbox, "id", None),
            "rows": payload.get("rows", []),
        }
    finally:
        if sandbox is not None:
            try:
                client.v2.delete(sandbox)
            except Exception:
                pass
        try:
            client.close()
        except Exception:
            pass


def run_python_job_in_daytona(script_source: str, label: str = "heatwave-job") -> dict[str, Any]:
    """Run an offline compute script (e.g. build_heat_offsets.py) inside an isolated Daytona v2 sandbox."""
    from daytona.v2 import Resources

    settings = get_settings()
    client = _build_daytona_client()
    sandbox = None
    try:
        sandbox = client.v2.create(
            "python:3.12-slim",
            name=label,
            resources=Resources(
                cpu=float(settings.daytona_default_cpu),
                memory=float(settings.daytona_default_memory_gib),
            ),
            lifecycle_policy={
                "idle_expiry_seconds": int(settings.daytona_auto_stop_minutes) * 60,
                "on_idle_timeout": "stop",
            },
        )
        result = sandbox.run_code(script_source)
        return {
            "sandbox_id": getattr(sandbox, "id", None),
            "stdout": getattr(result, "stdout", None) or getattr(result, "result", "") or "",
        }
    finally:
        if sandbox is not None:
            try:
                client.v2.delete(sandbox)
            except Exception:
                pass
        try:
            client.close()
        except Exception:
            pass
