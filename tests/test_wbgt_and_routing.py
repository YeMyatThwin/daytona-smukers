"""Unit tests for WBGT estimation, NEA bias correction, heat offsets, and cooling-place routing."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from app.ingest.open_meteo import HourlyWeatherPoint
from app.models import Block, CoolPlace
from app.risk.wbgt_forecast import (
    build_block_forecasts,
    classify_wbgt_band,
    estimate_outdoor_wbgt,
    estimate_wet_bulb_stull,
)
from app.routing.onemap import get_walking_route, is_place_open
from jobs.build_heat_offsets import compute_heat_offset

SGT = timezone(timedelta(hours=8))


def test_wbgt_model_reasonable_for_singapore_heat():
    tw = estimate_wet_bulb_stull(33.0, 65.0)
    assert 25.5 <= tw <= 28.5

    wbgt_night = estimate_outdoor_wbgt(27.0, 82.0, wind_ms=1.0, shortwave_wm2=0.0)
    wbgt_noon = estimate_outdoor_wbgt(34.0, 62.0, wind_ms=1.5, shortwave_wm2=850.0)
    assert wbgt_noon > wbgt_night + 4.0
    assert classify_wbgt_band(30.9) == "low"
    assert classify_wbgt_band(31.0) == "moderate"
    assert classify_wbgt_band(33.0) == "high"


def test_hotter_block_offset_and_bias_correction():
    t0 = datetime(2026, 5, 14, 13, 0, tzinfo=SGT)
    pts = [HourlyWeatherPoint(t0, 33.0, 65.0, 1.5, 800.0)]
    hot_offset = compute_heat_offset(3.7, 0.82, 11.0, 9.0)
    cool_offset = compute_heat_offset(1.4, 0.54, 35.0, 28.0)
    assert hot_offset > cool_offset

    fc_hot = build_block_forecasts("BLK-HOT", hot_offset, pts, nea_latest_wbgt_c=31.2)
    fc_cool = build_block_forecasts("BLK-COOL", cool_offset, pts, nea_latest_wbgt_c=31.2)
    assert fc_hot[0].forecast_wbgt_c > fc_cool[0].forecast_wbgt_c

    # Stale NEA flags low confidence
    fc_stale = build_block_forecasts("BLK-HOT", hot_offset, pts, nea_latest_wbgt_c=None, nea_is_stale=True)
    assert fc_stale[0].low_confidence is True


def test_routing_filters_closed_places_and_recommends_bus_when_far():
    blk = Block(block_id="B1", name="Blk 81", lat=1.3021, lon=103.9070)
    closed_cc = CoolPlace(
        place_id="P1",
        name="Closed CC",
        category="CC",
        address="Near",
        lat=1.3022,
        lon=103.9071,
        open_hour=9,
        close_hour=18,
    )
    open_far = CoolPlace(
        place_id="P2",
        name="Open Far Hub",
        category="Mall",
        address="Far",
        lat=1.3100,
        lon=103.9160,
        open_hour=8,
        close_hour=22,
        barrier_free=True,
        sheltered_access=True,
    )
    late_evening = datetime(2026, 5, 14, 20, 0, tzinfo=SGT)
    assert is_place_open(closed_cc, late_evening) is False
    assert is_place_open(open_far, late_evening) is True

    route = asyncio.run(get_walking_route(blk, [closed_cc, open_far], late_evening, prefer_barrier_free=True))
    assert route is not None
    assert route.cool_place.place_id == "P2"
    assert route.bus_option_recommended is True
    assert "onemap.gov.sg" in route.map_url
