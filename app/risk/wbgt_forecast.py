"""Outdoor WBGT estimation, NEA bias correction, and block-level downscaling.

Uses Stull's (2011) empirical wet-bulb temperature approximation combined with
a solar- and wind-adjusted outdoor WBGT model (ISO 7243 / Liljegren-aligned heuristic).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.ingest.open_meteo import HourlyWeatherPoint

SGT = timezone(timedelta(hours=8))


def estimate_wet_bulb_stull(temp_c: float, rh_pct: float) -> float:
    """Stull (2011) wet-bulb temperature formula (valid for typical tropical ranges)."""
    rh = max(5.0, min(100.0, rh_pct))
    t = temp_c
    tw = (
        t * math.atan(0.151977 * math.sqrt(rh + 8.313659))
        + math.atan(t + rh)
        - math.atan(rh - 1.676331)
        + 0.00391838 * (rh ** 1.5) * math.atan(0.023101 * rh)
        - 4.686035
    )
    return round(tw, 2)


def estimate_outdoor_wbgt(
    temp_c: float,
    rh_pct: float,
    wind_ms: float = 1.5,
    shortwave_wm2: float = 0.0,
) -> float:
    """Estimate outdoor WBGT (°C) from air temp, RH, wind speed, and solar irradiance.

    WBGT_out = 0.7 * T_nw + 0.2 * T_g + 0.1 * T_a
    where natural wet-bulb T_nw tracks Stull T_w with slight solar/wind adjustment,
    and black globe temp T_g rises above dry-bulb under solar load attenuated by wind.
    """
    tw = estimate_wet_bulb_stull(temp_c, rh_pct)
    wind = max(0.5, wind_ms)
    solar = max(0.0, shortwave_wm2)
    # Approximate globe temp excess under Singapore solar irradiance
    globe_excess = min(11.5, (solar / 1000.0) * (10.5 / math.sqrt(wind)))
    tg = temp_c + globe_excess
    # Natural wet-bulb is slightly elevated over aspirated wet-bulb in bright sun
    tnw = tw + min(1.8, (solar / 1000.0) * (1.2 / math.sqrt(wind)))
    wbgt = 0.7 * tnw + 0.2 * tg + 0.1 * temp_c
    return round(wbgt, 2)


def classify_wbgt_band(wbgt_c: float, low_max: float = 31.0, moderate_max: float = 33.0) -> str:
    if wbgt_c >= moderate_max:
        return "high"
    if wbgt_c >= low_max:
        return "moderate"
    return "low"


@dataclass
class BlockHourForecast:
    block_id: str
    target_time: datetime
    horizon_hours: int
    raw_wbgt_c: float
    bias_correction_c: float
    block_offset_c: float
    forecast_wbgt_c: float
    confidence_low_c: float
    confidence_high_c: float
    low_confidence: bool
    band: str
    source: str


def build_block_forecasts(
    block_id: str,
    block_heat_offset_c: float,
    hourly_points: list[HourlyWeatherPoint],
    nea_latest_wbgt_c: float | None = None,
    nea_is_stale: bool = False,
    low_max: float = 31.0,
    moderate_max: float = 33.0,
    low_confidence_spread_c: float = 1.5,
    source: str = "open_meteo+nea",
) -> list[BlockHourForecast]:
    """Compute 24h block WBGT forecasts with NEA bias correction and static heat offset."""
    if not hourly_points:
        return []

    raw_series = [
        estimate_outdoor_wbgt(p.temperature_c, p.humidity_pct, p.wind_ms, p.shortwave_wm2)
        for p in hourly_points
    ]

    # Bias-correct against nearest live NEA station reading (clamped for safety against outliers)
    bias = 0.0
    if nea_latest_wbgt_c is not None and not nea_is_stale:
        bias = max(-3.0, min(3.0, round(nea_latest_wbgt_c - raw_series[0], 2)))

    # Scale static surface-temperature offset gently by daytime solar factor (stronger in sun/afternoon)
    forecasts: list[BlockHourForecast] = []
    for idx, (pt, raw_wbgt) in enumerate(zip(hourly_points, raw_series)):
        solar_factor = 0.35 + 0.65 * min(1.0, max(0.0, pt.shortwave_wm2 / 650.0))
        effective_offset = round(block_heat_offset_c * solar_factor, 2)
        final_wbgt = round(raw_wbgt + bias + effective_offset, 2)

        # Uncertainty widens with forecast horizon and when NEA live reading is unavailable/stale
        base_unc = 0.45 if (nea_latest_wbgt_c is not None and not nea_is_stale) else 1.15
        spread = round(base_unc + idx * 0.055, 2)
        low_conf = nea_is_stale or (nea_latest_wbgt_c is None) or (spread * 2 >= low_confidence_spread_c * 1.6)

        forecasts.append(
            BlockHourForecast(
                block_id=block_id,
                target_time=pt.target_time,
                horizon_hours=idx + 1,
                raw_wbgt_c=raw_wbgt,
                bias_correction_c=bias,
                block_offset_c=effective_offset,
                forecast_wbgt_c=final_wbgt,
                confidence_low_c=round(final_wbgt - spread, 2),
                confidence_high_c=round(final_wbgt + spread, 2),
                low_confidence=low_conf,
                band=classify_wbgt_band(final_wbgt, low_max=low_max, moderate_max=moderate_max),
                source=source if not nea_is_stale else "open_meteo_only",
            )
        )
    return forecasts
