"""Open-Meteo hourly forecast ingest with 1-hour in-memory area cache."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"


@dataclass
class HourlyWeatherPoint:
    target_time: datetime
    temperature_c: float
    humidity_pct: float
    wind_ms: float
    shortwave_wm2: float
    dew_point_c: float | None = None
    surface_pressure_hpa: float | None = None


_cache: dict[tuple[float, float], tuple[datetime, list[HourlyWeatherPoint]]] = {}


def clear_cache() -> None:
    _cache.clear()


def parse_open_meteo_payload(payload: dict[str, Any]) -> list[HourlyWeatherPoint]:
    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    temps = hourly.get("temperature_2m") or []
    rhs = hourly.get("relative_humidity_2m") or []
    winds = hourly.get("wind_speed_10m") or []
    solars = hourly.get("shortwave_radiation") or []
    dews = hourly.get("dew_point_2m") or [None] * len(times)
    pressures = hourly.get("surface_pressure") or [None] * len(times)

    points: list[HourlyWeatherPoint] = []
    for i, ts in enumerate(times):
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            # Open-Meteo returns timezone-local ISO when timezone=Asia/Singapore is requested
            dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
        points.append(
            HourlyWeatherPoint(
                target_time=dt,
                temperature_c=float(temps[i]),
                humidity_pct=float(rhs[i]),
                wind_ms=float(winds[i]) / 3.6 if winds[i] is not None else 1.5,  # API returns km/h unless configured
                shortwave_wm2=float(solars[i]) if solars[i] is not None else 0.0,
                dew_point_c=float(dews[i]) if dews[i] is not None else None,
                surface_pressure_hpa=float(pressures[i]) if pressures[i] is not None else None,
            )
        )
    return points


async def fetch_open_meteo_hourly(
    lat: float,
    lon: float,
    cache_minutes: int = 60,
    horizon_hours: int = 24,
    timeout_seconds: float = 10.0,
    now: datetime | None = None,
) -> list[HourlyWeatherPoint]:
    """Fetch 24h hourly forecast, cached once per hour per rounded area coordinate."""
    current = now or datetime.now(timezone.utc)
    key = (round(lat, 2), round(lon, 2))
    cached = _cache.get(key)
    if cached and (current - cached[0]) < timedelta(minutes=cache_minutes):
        return cached[1][:horizon_hours]

    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": "temperature_2m,relative_humidity_2m,wind_speed_10m,shortwave_radiation,dew_point_2m,surface_pressure",
        "wind_speed_unit": "kmh",
        "forecast_days": 2,
        "timezone": "Asia/Singapore",
    }
    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        resp = await client.get(OPEN_METEO_URL, params=params)
        resp.raise_for_status()
        points = parse_open_meteo_payload(resp.json())

    _cache[key] = (current, points)
    return points[:horizon_hours]


def generate_synthetic_hot_day(base_time: datetime, peak_temp_c: float = 34.5) -> list[HourlyWeatherPoint]:
    """Generate a realistic Singapore hot-day hourly profile for offline demo / fallback."""
    sgt = timezone(timedelta(hours=8))
    start = base_time.astimezone(sgt).replace(minute=0, second=0, microsecond=0)
    points: list[HourlyWeatherPoint] = []
    for h in range(24):
        target = start + timedelta(hours=h)
        hour = target.hour
        # Diurnal curve peaking around 14:00 SGT
        diurnal = max(0.0, 1.0 - abs(hour - 14) / 9.0)
        temp = round(27.0 + (peak_temp_c - 27.0) * diurnal, 1)
        rh = round(84.0 - 22.0 * diurnal, 1)
        solar = round(max(0.0, 860.0 * (1.0 - abs(hour - 13) / 6.0)), 1) if 7 <= hour <= 19 else 0.0
        wind = round(1.1 + 1.4 * diurnal, 2)
        points.append(
            HourlyWeatherPoint(
                target_time=target,
                temperature_c=temp,
                humidity_pct=rh,
                wind_ms=wind,
                shortwave_wm2=solar,
            )
        )
    return points
