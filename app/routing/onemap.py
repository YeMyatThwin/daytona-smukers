"""OneMap SLA walking route to the nearest open cooling place (F4)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

from app.config import get_rules, get_settings
from app.ingest.nea_wbgt import haversine_km
from app.models import Block, CoolPlace

SGT = timezone(timedelta(hours=8))
ONEMAP_TOKEN_URL = "https://www.onemap.gov.sg/api/auth/post/getToken"
ONEMAP_ROUTE_URL = "https://www.onemap.gov.sg/api/public/routingsvc/route"

_token_cache: tuple[str, float] | None = None


@dataclass
class RouteResult:
    cool_place: CoolPlace
    distance_m: int
    walk_minutes: int
    sheltered: bool
    barrier_free: bool
    route_text: str
    map_url: str
    bus_option_recommended: bool = False
    source: str = "fallback_haversine"


def is_place_open(place: CoolPlace, arrival_time: datetime) -> bool:
    dt_sgt = arrival_time.astimezone(SGT) if arrival_time.tzinfo else arrival_time.replace(tzinfo=SGT)
    hour = dt_sgt.hour
    return place.open_hour <= hour < place.close_hour


def pick_nearest_open_cool_place(
    block: Block,
    places: list[CoolPlace],
    arrival_time: datetime,
    prefer_barrier_free: bool = False,
) -> CoolPlace | None:
    open_places = [p for p in places if is_place_open(p, arrival_time)]
    candidates = open_places or places
    if not candidates:
        return None

    def score(p: CoolPlace) -> tuple[int, int, float]:
        bf_penalty = 0 if (not prefer_barrier_free or p.barrier_free) else 1
        sh_penalty = 0 if p.sheltered_access else 1
        dist = haversine_km(block.lat, block.lon, p.lat, p.lon)
        return (bf_penalty, sh_penalty, dist)

    return min(candidates, key=score)


async def _get_onemap_token(timeout_seconds: float = 8.0) -> str | None:
    global _token_cache
    settings = get_settings()
    if not settings.is_onemap_configured():
        return None
    now_ts = datetime.now(timezone.utc).timestamp()
    if _token_cache and _token_cache[1] > now_ts + 300:
        return _token_cache[0]
    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        resp = await client.post(
            ONEMAP_TOKEN_URL,
            json={"email": settings.onemap_email, "password": settings.onemap_password},
        )
        resp.raise_for_status()
        data = resp.json()
        token = data.get("access_token")
        expiry = float(data.get("expiry_timestamp", now_ts + 3600))
        if token:
            _token_cache = (token, expiry)
        return token


def build_onemap_link(block: Block, place: CoolPlace) -> str:
    return (
        f"https://www.onemap.gov.sg/directions/"
        f"?route=walk&start={block.lat:.5f},{block.lon:.5f}&end={place.lat:.5f},{place.lon:.5f}"
    )


async def get_walking_route(
    block: Block,
    places: list[CoolPlace],
    arrival_time: datetime,
    prefer_barrier_free: bool = False,
    rules: dict | None = None,
) -> RouteResult | None:
    """Return walking route text + OneMap link to the nearest open cooling place."""
    place = pick_nearest_open_cool_place(block, places, arrival_time, prefer_barrier_free=prefer_barrier_free)
    if place is None:
        return None

    r_cfg = (rules or get_rules())["routing"]
    max_walk = int(r_cfg["max_walk_minutes"])
    walk_speed = float(r_cfg["walk_speed_m_per_min"])
    map_url = build_onemap_link(block, place)

    # Attempt live OneMap routing when credentials are configured
    try:
        token = await _get_onemap_token()
        if token:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(
                    ONEMAP_ROUTE_URL,
                    headers={"Authorization": token},
                    params={
                        "start": f"{block.lat},{block.lon}",
                        "end": f"{place.lat},{place.lon}",
                        "routeType": "walk",
                    },
                )
                resp.raise_for_status()
                payload = resp.json()
                summary = payload.get("route_summary") or {}
                dist_m = int(summary.get("total_distance", 0))
                walk_min = max(1, round(summary.get("total_time", 60) / 60))
                steps = [s.get("instruction", "") for s in (payload.get("route_instructions") or [])[:3]]
                step_text = " → ".join(s for s in steps if s) or f"Head directly to {place.name}"
                bus_hint = walk_min > max_walk
                if bus_hint:
                    step_text += " (Over 10 min walk — consider taking a short bus ride along Marine Parade Rd.)"
                return RouteResult(
                    cool_place=place,
                    distance_m=dist_m,
                    walk_minutes=walk_min,
                    sheltered=place.sheltered_access,
                    barrier_free=place.barrier_free,
                    route_text=f"{place.name} ({dist_m} m, ~{walk_min} min walk): {step_text}",
                    map_url=map_url,
                    bus_option_recommended=bus_hint,
                    source="onemap_live",
                )
    except Exception:
        pass

    # Deterministic offline fallback using haversine distance × urban walkway factor (1.25)
    straight_m = haversine_km(block.lat, block.lon, place.lat, place.lon) * 1000
    est_dist_m = max(40, int(round(straight_m * 1.25, -1)))
    walk_min = max(1, round(est_dist_m / walk_speed))
    access_bits = []
    if place.sheltered_access:
        access_bits.append("sheltered linkway")
    if place.barrier_free:
        access_bits.append("barrier-free")
    access_str = f" via {', '.join(access_bits)}" if access_bits else ""
    bus_hint = walk_min > max_walk
    bus_note = " (Consider a short bus ride along Marine Parade Rd if heat feels intense.)" if bus_hint else ""
    text = f"{place.name} ({est_dist_m} m, ~{walk_min} min walk{access_str}). Open {place.open_hour:02d}:00–{place.close_hour:02d}:00.{bus_note}"

    return RouteResult(
        cool_place=place,
        distance_m=est_dist_m,
        walk_minutes=walk_min,
        sheltered=place.sheltered_access,
        barrier_free=place.barrier_free,
        route_text=text,
        map_url=map_url,
        bus_option_recommended=bus_hint,
        source="fallback_haversine",
    )
