"""NEA and Open-Meteo ingest, and the per-block WBGT forecast."""
import logging
import math
from datetime import datetime, timedelta

import httpx
from sqlmodel import delete, select

from app.config import RULES, env, now_sg
from app.models import Block, Forecast, session

log = logging.getLogger(__name__)
NEA = "https://api-open.data.gov.sg/v2/real-time/api/weather"
METEO = "https://api.open-meteo.com/v1/forecast"
_cache: dict = {}


def km(lat1, lon1, lat2, lon2) -> float:
    a, b = math.radians(lat1), math.radians(lat2)
    h = (math.sin((b - a) / 2) ** 2
         + math.cos(a) * math.cos(b) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 12742 * math.asin(math.sqrt(h))


def estimate_wbgt(temp, rh, wind_ms, solar_wm2) -> float:
    """Outdoor WBGT from standard weather data: Ono & Tonouchi (2014) regression."""
    s = solar_wm2 / 1000
    return (0.735 * temp + 0.0374 * rh + 0.00292 * temp * rh
            + 7.619 * s - 4.557 * s * s - 0.0572 * wind_ms - 4.064)


def parse_nea(payload: dict) -> list[dict]:
    rec = max(payload["data"]["records"], key=lambda r: r["datetime"])
    at = datetime.fromisoformat(rec["datetime"]).replace(tzinfo=None)
    out = []
    for r in rec["item"]["readings"]:
        try:
            out.append({"name": r["station"]["name"], "wbgt": float(r["wbgt"]), "at": at,
                        "lat": float(r["location"]["latitude"]), "lon": float(r["location"]["longitude"])})
        except (KeyError, TypeError, ValueError):
            continue  # a station can report "NA"
    return out


def fetch_nea() -> list[dict]:
    headers = {"x-api-key": env("DATA_GOV_SG_API_KEY")} if env("DATA_GOV_SG_API_KEY") else {}
    r = httpx.get(NEA, params={"api": "wbgt"}, headers=headers, timeout=15)
    r.raise_for_status()
    return parse_nea(r.json())


def fetch_meteo(lat: float, lon: float, now: datetime) -> list[tuple[datetime, float]]:
    """One call per hour for the pilot area; an older copy is reused if a call fails."""
    hour = now.replace(minute=0, second=0, microsecond=0)
    if _cache.get("hour") == hour:
        return _cache["rows"]
    try:
        r = httpx.get(METEO, timeout=15, params={
            "latitude": lat, "longitude": lon, "forecast_hours": 25, "wind_speed_unit": "ms",
            "timezone": "Asia/Singapore",
            "hourly": "temperature_2m,relative_humidity_2m,wind_speed_10m,shortwave_radiation"})
        r.raise_for_status()
        h = r.json()["hourly"]
        rows = [(datetime.fromisoformat(t), estimate_wbgt(*v)) for t, *v in zip(
            h["time"], h["temperature_2m"], h["relative_humidity_2m"],
            h["wind_speed_10m"], h["shortwave_radiation"]) if None not in v]
        if not rows:
            raise ValueError("Open-Meteo returned no usable rows")
        _cache.update(hour=hour, rows=rows)
        return rows
    except Exception:
        age = hour - _cache["hour"] if _cache else None
        if age and age <= timedelta(hours=RULES["forecast"]["stale_forecast_hours"]):
            log.exception("Open-Meteo failed; reusing the forecast from %s", _cache["hour"])
            return _cache["rows"]
        raise


def block_forecast(block, rows, stations, now) -> tuple[list[tuple[datetime, float]], bool]:
    """Bias-correct against the nearest station, then add the block's heat offset."""
    cfg = RULES["forecast"]
    fresh = [s for s in stations if now - s["at"] <= timedelta(minutes=cfg["stale_obs_minutes"])]
    bias = 0.0
    if fresh:
        near = min(fresh, key=lambda s: km(block.lat, block.lon, s["lat"], s["lon"]))
        current = min(rows, key=lambda r: abs(r[0] - now))[1]
        bias = max(-cfg["max_bias"], min(cfg["max_bias"], near["wbgt"] - current))
    out = []
    for t, w in rows:
        if t < now - timedelta(hours=1):
            continue
        # Fade the correction: a shower now must not hide tomorrow's heat.
        fade = max(0.0, 1 - max(0.0, (t - now).total_seconds() / 3600) / cfg["bias_decay_hours"])
        out.append((t, round(w + bias * fade + block.heat_offset, 2)))
    return out, not fresh


def refresh_forecasts() -> None:
    now = now_sg()
    try:
        stations = fetch_nea()
    except Exception:
        log.exception("NEA WBGT failed; forecast will be flagged low confidence")
        stations = []
    with session() as s:
        blocks = s.exec(select(Block)).all()
    if not blocks:
        return
    lat = sum(b.lat for b in blocks) / len(blocks)
    lon = sum(b.lon for b in blocks) / len(blocks)
    rows = fetch_meteo(lat, lon, now)
    stale = _cache["hour"] < now.replace(minute=0, second=0, microsecond=0)
    with session() as s:
        s.exec(delete(Forecast))
        for b in blocks:
            series, low = block_forecast(b, rows, stations, now)
            s.add_all(Forecast(block_id=b.id, time=t, wbgt=w, low_confidence=low or stale,
                               updated_at=now) for t, w in series)
        s.commit()
