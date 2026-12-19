"""Offline job: compute static per-block heat offsets (local or inside Daytona sandbox).

Combines Landsat LST delta, URA building density, tree cover %, and open space %
into `data/static/block_offsets.csv` with ZERO runtime LLM or Cooling Singapore API calls.
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

BLOCKS_CSV = BASE_DIR / "data" / "static" / "blocks.csv"
OFFSETS_CSV = BASE_DIR / "data" / "static" / "block_offsets.csv"


def compute_heat_offset(
    landsat_lst_delta_c: float,
    building_density: float,
    tree_cover_pct: float,
    open_space_pct: float,
) -> float:
    """Deterministic physical heuristic for urban heat island offset (°C) relative to island mean."""
    raw = (
        0.55 * landsat_lst_delta_c
        + 1.35 * building_density
        - 0.022 * tree_cover_pct
        - 0.012 * open_space_pct
    )
    return round(max(0.2, min(4.5, raw)), 2)


def run_build_heat_offsets(use_daytona: bool = False) -> dict:
    with BLOCKS_CSV.open("r", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))

    sandbox_id = None
    mode = "local"
    if use_daytona:
        from app.config import get_settings
        from app.sandbox.daytona_runner import run_python_job_in_daytona

        if get_settings().is_daytona_configured():
            script = f"""
import json
rows = {rows!r}
out = []
for r in rows:
    lst = float(r['landsat_lst_delta_c'])
    bd = float(r['building_density'])
    tc = float(r['tree_cover_pct'])
    os_ = float(r['open_space_pct'])
    offset = round(max(0.2, min(4.5, 0.55 * lst + 1.35 * bd - 0.022 * tc - 0.012 * os_)), 2)
    out.append({{'block_id': r['block_id'], 'name': r['name'], 'heat_offset_c': offset}})
print(json.dumps(out))
"""
            res = run_python_job_in_daytona(script, label="heatwave-build-offsets")
            computed = json.loads(res["stdout"].strip().splitlines()[-1])
            sandbox_id = res.get("sandbox_id")
            mode = "daytona_sandbox"
        else:
            use_daytona = False

    if not use_daytona:
        computed = [
            {
                "block_id": r["block_id"],
                "name": r["name"],
                "heat_offset_c": compute_heat_offset(
                    landsat_lst_delta_c=float(r["landsat_lst_delta_c"]),
                    building_density=float(r["building_density"]),
                    tree_cover_pct=float(r["tree_cover_pct"]),
                    open_space_pct=float(r["open_space_pct"]),
                ),
            }
            for r in rows
        ]

    computed.sort(key=lambda x: x["heat_offset_c"], reverse=True)
    with OFFSETS_CSV.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["block_id", "name", "heat_offset_c"])
        writer.writeheader()
        writer.writerows(computed)

    return {
        "mode": mode,
        "sandbox_id": sandbox_id,
        "blocks_processed": len(computed),
        "output_file": str(OFFSETS_CSV),
        "hottest_block": computed[0],
        "coolest_block": computed[-1],
        "results": computed,
    }


if __name__ == "__main__":
    use_dtn = "--daytona" in sys.argv
    summary = run_build_heat_offsets(use_daytona=use_dtn)
    print(f"Computed {summary['blocks_processed']} block offsets ({summary['mode']})")
    print(f"  Hottest: {summary['hottest_block']['name']} (+{summary['hottest_block']['heat_offset_c']}°C)")
    print(f"  Coolest: {summary['coolest_block']['name']} (+{summary['coolest_block']['heat_offset_c']}°C)")
    for row in summary["results"]:
        print(f"  {row['block_id']}  {row['name']:<30} +{row['heat_offset_c']:.2f}°C")
