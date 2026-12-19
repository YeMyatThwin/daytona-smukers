"""Database engine, session helpers, and anonymised snapshot export for Daytona."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from sqlmodel import Session, SQLModel, create_engine, select

from app.config import BASE_DIR, get_settings
from app.models import (
    Alert,
    Block,
    CoolPlace,
    ForecastSnapshot,
    Resident,
    Task,
    Volunteer,
)

_engine = None


def get_engine(database_url: str | None = None):
    global _engine
    if database_url is not None:
        connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
        return create_engine(database_url, echo=False, connect_args=connect_args)
    if _engine is None:
        url = get_settings().database_url
        connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
        _engine = create_engine(url, echo=False, connect_args=connect_args)
    return _engine


def init_db(engine=None) -> None:
    eng = engine or get_engine()
    SQLModel.metadata.create_all(eng)


@contextmanager
def get_session(engine=None) -> Iterator[Session]:
    eng = engine or get_engine()
    with Session(eng) as session:
        yield session


def session_dependency() -> Iterator[Session]:
    with Session(get_engine()) as session:
        yield session


# Exact schema exposed to the LLM copilot and Daytona sandbox (NO PII, NO unit numbers, NO names).
ANONYMISED_SCHEMA_SQL = """
CREATE TABLE blocks (
    block_id TEXT PRIMARY KEY,
    name TEXT,
    planning_area TEXT,
    building_density REAL,
    tree_cover_pct REAL,
    heat_offset_c REAL
);
CREATE TABLE cooling_places (
    place_id TEXT PRIMARY KEY,
    name TEXT,
    category TEXT,
    open_hour INTEGER,
    close_hour INTEGER,
    barrier_free INTEGER,
    sheltered_access INTEGER
);
CREATE TABLE block_demographics (
    block_id TEXT PRIMARY KEY,
    enrolled_residents INTEGER,
    high_vulnerability_count INTEGER,
    volunteer_count INTEGER,
    opted_out_count INTEGER
);
CREATE TABLE forecasts (
    block_id TEXT,
    target_time TEXT,
    horizon_hours INTEGER,
    forecast_wbgt_c REAL,
    band TEXT,
    low_confidence INTEGER
);
CREATE TABLE alerts (
    id INTEGER PRIMARY KEY,
    block_id TEXT,
    target_time TEXT,
    forecast_wbgt_c REAL,
    band TEXT,
    action TEXT,
    language TEXT,
    vulnerability_tier TEXT,
    status TEXT,
    check_in_required INTEGER,
    caregiver_notified INTEGER,
    reminder_sent INTEGER,
    sent_at TEXT,
    replied_at TEXT
);
CREATE TABLE tasks (
    id INTEGER PRIMARY KEY,
    alert_id INTEGER,
    block_id TEXT,
    status TEXT,
    outcome TEXT,
    created_at TEXT,
    accepted_at TEXT,
    duty_officer_alerted_at TEXT,
    closed_at TEXT
);
"""


def export_anonymised_snapshot(session: Session, output_path: Path | None = None) -> Path:
    """Create a fresh block-level SQLite snapshot with ZERO names, chat IDs, or unit numbers."""
    target = output_path or (BASE_DIR / "data" / "snapshots" / "copilot_anon.db")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()

    conn = sqlite3.connect(str(target))
    try:
        conn.executescript(ANONYMISED_SCHEMA_SQL)

        blocks = session.exec(select(Block)).all()
        conn.executemany(
            "INSERT INTO blocks VALUES (?, ?, ?, ?, ?, ?)",
            [
                (b.block_id, b.name, b.planning_area, b.building_density, b.tree_cover_pct, b.heat_offset_c)
                for b in blocks
            ],
        )

        places = session.exec(select(CoolPlace)).all()
        conn.executemany(
            "INSERT INTO cooling_places VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (p.place_id, p.name, p.category, p.open_hour, p.close_hour, int(p.barrier_free), int(p.sheltered_access))
                for p in places
            ],
        )

        residents = session.exec(select(Resident)).all()
        volunteers = session.exec(select(Volunteer)).all()
        demo_rows = []
        for b in blocks:
            blk_res = [r for r in residents if r.block_id == b.block_id]
            active_res = [r for r in blk_res if not r.opted_out]
            high_vuln = sum(
                1
                for r in active_res
                if (int(r.age_band == "75+") + int(r.lives_alone) + int(r.no_air_con) + int(r.mobility_needs)) >= 2
            )
            vol_count = sum(1 for v in volunteers if v.block_id == b.block_id and v.vetted)
            demo_rows.append(
                (b.block_id, len(active_res), high_vuln, vol_count, len(blk_res) - len(active_res))
            )
        conn.executemany("INSERT INTO block_demographics VALUES (?, ?, ?, ?, ?)", demo_rows)

        forecasts = session.exec(select(ForecastSnapshot)).all()
        conn.executemany(
            "INSERT INTO forecasts VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    f.block_id,
                    f.target_time.isoformat(),
                    f.horizon_hours,
                    f.forecast_wbgt_c,
                    f.band,
                    int(f.low_confidence),
                )
                for f in forecasts
            ],
        )

        alerts = session.exec(select(Alert)).all()
        conn.executemany(
            "INSERT INTO alerts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    a.id,
                    a.block_id,
                    a.target_time.isoformat(),
                    a.forecast_wbgt_c,
                    a.band,
                    a.action,
                    a.language,
                    a.vulnerability_tier,
                    a.status,
                    int(a.check_in_required),
                    int(a.caregiver_notified),
                    int(a.reminder_sent),
                    a.sent_at.isoformat() if a.sent_at else None,
                    a.replied_at.isoformat() if a.replied_at else None,
                )
                for a in alerts
            ],
        )

        tasks = session.exec(select(Task)).all()
        conn.executemany(
            "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    t.id,
                    t.alert_id,
                    t.block_id,
                    t.status,
                    t.outcome,
                    t.created_at.isoformat() if t.created_at else None,
                    t.accepted_at.isoformat() if t.accepted_at else None,
                    t.duty_officer_alerted_at.isoformat() if t.duty_officer_alerted_at else None,
                    t.closed_at.isoformat() if t.closed_at else None,
                )
                for t in tasks
            ],
        )

        conn.commit()
    finally:
        conn.close()

    return target
