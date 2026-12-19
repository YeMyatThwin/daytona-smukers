"""Idempotent seed loader for Marine Parade static data and demo records."""
from __future__ import annotations

import csv
import json
from pathlib import Path

from sqlmodel import Session

from app.config import BASE_DIR
from app.models import Block, Caregiver, CoolPlace, Resident, Volunteer

STATIC_DIR = BASE_DIR / "data" / "static"


def seed_database(session: Session, static_dir: Path | None = None) -> dict[str, int]:
    src = static_dir or STATIC_DIR
    counts = {"blocks": 0, "cooling_places": 0, "caregivers": 0, "residents": 0, "volunteers": 0}

    # Prefer computed block_offsets.csv if generated, else blocks.csv
    offsets_map: dict[str, float] = {}
    offsets_file = src / "block_offsets.csv"
    if offsets_file.exists():
        with offsets_file.open("r", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                offsets_map[row["block_id"]] = float(row["heat_offset_c"])

    blocks_file = src / "blocks.csv"
    with blocks_file.open("r", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            block_id = row["block_id"]
            if session.get(Block, block_id) is None:
                session.add(
                    Block(
                        block_id=block_id,
                        name=row["name"],
                        planning_area=row.get("planning_area", "Marine Parade"),
                        lat=float(row["lat"]),
                        lon=float(row["lon"]),
                        building_density=float(row["building_density"]),
                        tree_cover_pct=float(row["tree_cover_pct"]),
                        open_space_pct=float(row["open_space_pct"]),
                        landsat_lst_delta_c=float(row["landsat_lst_delta_c"]),
                        ema_cooling_load_proxy=float(row.get("ema_cooling_load_proxy", 0.0)),
                        heat_offset_c=offsets_map.get(block_id, float(row["heat_offset_c"])),
                    )
                )
                counts["blocks"] += 1

    cool_file = src / "cooling_places.json"
    with cool_file.open("r", encoding="utf-8") as fh:
        for item in json.load(fh):
            if session.get(CoolPlace, item["place_id"]) is None:
                session.add(CoolPlace(**item))
                counts["cooling_places"] += 1

    seed_file = src / "seed_data.json"
    with seed_file.open("r", encoding="utf-8") as fh:
        data = json.load(fh)

    for cg in data.get("caregivers", []):
        if session.get(Caregiver, cg["caregiver_id"]) is None:
            session.add(Caregiver(**cg))
            counts["caregivers"] += 1

    for res in data.get("residents", []):
        if session.get(Resident, res["resident_id"]) is None:
            session.add(Resident(**res))
            counts["residents"] += 1

    for vol in data.get("volunteers", []):
        if session.get(Volunteer, vol["volunteer_id"]) is None:
            session.add(Volunteer(**vol))
            counts["volunteers"] += 1

    session.commit()
    return counts


if __name__ == "__main__":
    from app.db import get_session, init_db

    init_db()
    with get_session() as s:
        result = seed_database(s)
        print("Seeded:", result)
