"""Persist block forecasts and compute vulnerability-adjusted resident risk scores."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlmodel import Session, delete, select

from app.config import get_rules
from app.ingest.nea_wbgt import StationWBGT, fetch_nea_wbgt, find_nearest_station
from app.ingest.open_meteo import (
    HourlyWeatherPoint,
    fetch_open_meteo_hourly,
    generate_synthetic_hot_day,
)
from app.models import Block, ForecastSnapshot, Resident, WeatherReading
from app.risk.wbgt_forecast import build_block_forecasts


def compute_vulnerability_score(resident: Resident, rules: dict | None = None) -> int:
    cfg = (rules or get_rules())["vulnerability"]
    w = cfg["weights"]
    return (
        (w["age_band_75_plus"] if resident.age_band == "75+" else 0)
        + (w["lives_alone"] if resident.lives_alone else 0)
        + (w["no_air_con"] if resident.no_air_con else 0)
        + (w["mobility_needs"] if resident.mobility_needs else 0)
    )


def get_vulnerability_tier(resident: Resident, rules: dict | None = None) -> str:
    cfg = (rules or get_rules())["vulnerability"]
    score = compute_vulnerability_score(resident, rules)
    return "high" if score >= cfg["high_risk_threshold"] else "standard"


def compute_personal_risk_score(wbgt_c: float, resident: Resident, rules: dict | None = None) -> float:
    """Personal risk score = heat excess × vulnerability multiplier (0–10 scale)."""
    vuln = compute_vulnerability_score(resident, rules)
    heat_factor = max(0.0, (wbgt_c - 26.0) / 10.0)  # ~0.5 at 31°C, ~0.7 at 33°C, ~0.9 at 35°C
    vuln_multiplier = 1.0 + 0.35 * vuln
    return round(min(10.0, heat_factor * vuln_multiplier * 5.0), 2)


async def refresh_forecasts(
    session: Session,
    use_synthetic_if_offline: bool = True,
    synthetic_peak_temp_c: float = 34.5,
    stations_override: list[StationWBGT] | None = None,
    hourly_override: list[HourlyWeatherPoint] | None = None,
    now: datetime | None = None,
) -> dict:
    """Pull live NEA WBGT + Open-Meteo (with graceful fallback), persist 24h block forecasts."""
    rules = get_rules()
    wbgt_cfg = rules["wbgt_bands"]
    fc_cfg = rules["forecast"]
    current = now or datetime.now(timezone.utc)

    source_notes = []
    stations: list[StationWBGT] = []
    nea_is_stale = False
    if stations_override is not None:
        stations = stations_override
        source_notes.append("nea_override")
    else:
        try:
            stations = await fetch_nea_wbgt()
            if stations:
                source_notes.append(f"nea_live({len(stations)} stations)")
            else:
                nea_is_stale = True
                source_notes.append("nea_empty")
        except Exception as exc:
            nea_is_stale = True
            source_notes.append(f"nea_fallback({type(exc).__name__})")

    for st in stations:
        session.add(
            WeatherReading(
                source="nea_wbgt",
                station_id=st.station_id,
                station_name=st.station_name,
                lat=st.lat,
                lon=st.lon,
                wbgt_c=st.wbgt_c,
                recorded_at=st.recorded_at,
            )
        )

    center = fc_cfg["fallback_center"]
    hourly: list[HourlyWeatherPoint] = []
    weather_source = "open_meteo+nea"
    if hourly_override is not None:
        hourly = hourly_override
        source_notes.append("hourly_override")
        weather_source = "replay"
    else:
        try:
            hourly = await fetch_open_meteo_hourly(
                lat=center["lat"],
                lon=center["lon"],
                cache_minutes=fc_cfg["open_meteo_cache_minutes"],
                horizon_hours=fc_cfg["horizon_hours"],
                now=current,
            )
            source_notes.append(f"open_meteo_live({len(hourly)}h)")
        except Exception as exc:
            if not use_synthetic_if_offline:
                raise
            hourly = generate_synthetic_hot_day(current, peak_temp_c=synthetic_peak_temp_c)
            weather_source = "synthetic_hot_day"
            nea_is_stale = True
            source_notes.append(f"synthetic_fallback({type(exc).__name__})")

    # Replace previous forecast snapshot batch so `/risk` always reflects latest run cleanly
    session.exec(delete(ForecastSnapshot))
    blocks = session.exec(select(Block)).all()

    total_rows = 0
    peak_wbgt = 0.0
    for blk in blocks:
        nearest_st, _dist = find_nearest_station(blk.lat, blk.lon, stations)
        nea_val = nearest_st.wbgt_c if nearest_st else None
        fc_rows = build_block_forecasts(
            block_id=blk.block_id,
            block_heat_offset_c=blk.heat_offset_c,
            hourly_points=hourly,
            nea_latest_wbgt_c=nea_val,
            nea_is_stale=nea_is_stale,
            low_max=wbgt_cfg["low_max"],
            moderate_max=wbgt_cfg["moderate_max"],
            low_confidence_spread_c=fc_cfg["low_confidence_spread_c"],
            source=weather_source,
        )
        for row in fc_rows:
            peak_wbgt = max(peak_wbgt, row.forecast_wbgt_c)
            session.add(
                ForecastSnapshot(
                    block_id=row.block_id,
                    target_time=row.target_time,
                    horizon_hours=row.horizon_hours,
                    raw_wbgt_c=row.raw_wbgt_c,
                    bias_correction_c=row.bias_correction_c,
                    block_offset_c=row.block_offset_c,
                    forecast_wbgt_c=row.forecast_wbgt_c,
                    confidence_low_c=row.confidence_low_c,
                    confidence_high_c=row.confidence_high_c,
                    low_confidence=row.low_confidence,
                    band=row.band,
                    source=row.source,
                    created_at=current,
                )
            )
            total_rows += 1

    session.commit()
    return {
        "blocks": len(blocks),
        "forecast_rows": total_rows,
        "peak_wbgt_c": round(peak_wbgt, 2),
        "nea_stations": len(stations),
        "nea_stale": nea_is_stale,
        "sources": source_notes,
        "updated_at": current.isoformat(),
    }
