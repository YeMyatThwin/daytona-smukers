"""NEA real-time WBGT ingest from data.gov.sg v2 API."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

from app.config import get_settings

NEA_WBGT_URL = "https://api-open.data.gov.sg/v2/real-time/api/weather?api=wbgt"


@dataclass
class StationWBGT:
    station_id: str
    station_name: str
    lat: float
    lon: float
    wbgt_c: float
    recorded_at: datetime


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def parse_nea_wbgt_payload(payload: dict[str, Any]) -> list[StationWBGT]:
    """Parse data.gov.sg v2 WBGT JSON payload into StationWBGT objects."""
    data = payload.get("data") or {}
    raw_stations = data.get("stations") or []
    station_map: dict[str, dict[str, Any]] = {s["id"]: s for s in raw_stations if "id" in s}

    # Handle both `readings` and `records` shapes used across v2 weather API revisions
    readings_list = data.get("readings") or data.get("records") or []
    if not readings_list:
        return []

    latest = readings_list[0]
    ts_str = latest.get("timestamp") or latest.get("datetime")
    recorded_at = (
        datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if ts_str
        else datetime.now(timezone.utc)
    )

    items = latest.get("data") or latest.get("item", {}).get("readings") or []
    results: list[StationWBGT] = []
    for entry in items:
        st_id = entry.get("stationId") or entry.get("station_id") or entry.get("station", {}).get("id")
        raw_val = entry.get("value") if "value" in entry else entry.get("wbgt")
        if raw_val is None or st_id not in station_map:
            continue
        st = station_map[st_id]
        loc = st.get("location") or {}
        lat = loc.get("latitude") or loc.get("lat")
        lon = loc.get("longitude") or loc.get("lon")
        if lat is None or lon is None:
            continue
        try:
            wbgt_val = float(raw_val)
        except (TypeError, ValueError):
            continue
        results.append(
            StationWBGT(
                station_id=st_id,
                station_name=st.get("name", st_id),
                lat=float(lat),
                lon=float(lon),
                wbgt_c=wbgt_val,
                recorded_at=recorded_at,
            )
        )
    return results


async def fetch_nea_wbgt(timeout_seconds: float = 10.0) -> list[StationWBGT]:
    """Fetch live WBGT readings from NEA (data.gov.sg). Returns [] on network failure."""
    settings = get_settings()
    headers = {"Accept": "application/json"}
    if settings.data_gov_sg_api_key:
        headers["x-api-key"] = settings.data_gov_sg_api_key

    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        resp = await client.get(NEA_WBGT_URL, headers=headers)
        resp.raise_for_status()
        return parse_nea_wbgt_payload(resp.json())


def find_nearest_station(
    lat: float,
    lon: float,
    stations: list[StationWBGT],
) -> tuple[StationWBGT | None, float]:
    """Return nearest station and distance in km."""
    if not stations:
        return None, float("inf")
    nearest = min(stations, key=lambda s: haversine_km(lat, lon, s.lat, s.lon))
    return nearest, haversine_km(lat, lon, nearest.lat, nearest.lon)
