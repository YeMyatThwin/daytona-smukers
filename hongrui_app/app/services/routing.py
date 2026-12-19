"""Nearest open cool place and the walking route to it (OneMap)."""
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlencode

import httpx

from app.config import RULES, env
from app.services.weather import km

log = logging.getLogger(__name__)
ONEMAP = "https://www.onemap.gov.sg/api"
_token = {"value": "", "until": 0.0}
_routes: dict = {}


@dataclass
class Route:
    place: str
    minutes: int
    metres: int
    link: str
    opens_at: str = ""  # set when the place is still closed on arrival
    steps: str = ""     # OneMap gives English directions only


def is_open(place, at: datetime) -> bool:
    return place.opens <= at.strftime("%H:%M") < place.closes


def _get_token() -> str:
    if time.time() > _token["until"]:
        r = httpx.post(f"{ONEMAP}/auth/post/getToken", timeout=10, json={
            "email": env("ONEMAP_EMAIL"), "password": env("ONEMAP_PASSWORD")})
        r.raise_for_status()
        _token.update(value=r.json()["access_token"], until=time.time() + 86400)
    return _token["value"]


def _walk(block, place) -> tuple[int, int, str]:
    key = (block.id, place.name)
    if key in _routes:
        return _routes[key]
    if env("ONEMAP_EMAIL") and env("ONEMAP_PASSWORD"):
        try:
            r = httpx.get(f"{ONEMAP}/public/routingsvc/route", timeout=10,
                          headers={"Authorization": _get_token()},
                          params={"start": f"{block.lat},{block.lon}",
                                  "end": f"{place.lat},{place.lon}", "routeType": "walk"})
            r.raise_for_status()
            d = r.json()
            metres = int(d["route_summary"]["total_distance"])
            steps = "; ".join(str(i[9]) for i in d.get("route_instructions", [])[:4] if len(i) > 9)
            _routes[key] = (max(1, round(metres / 60)), metres, steps)  # 1 m/s: an older walker
            return _routes[key]
        except Exception:
            log.exception("OneMap failed; using a distance estimate")
    metres = int(km(block.lat, block.lon, place.lat, place.lon) * 1300)  # 1.3 = street detour
    return max(1, round(metres / 60)), metres, ""


def find_route(block, places, now: datetime, heat_at: datetime) -> Route | None:
    heat_at = max(heat_at, now)
    near = sorted(places, key=lambda p: km(block.lat, block.lon, p.lat, p.lon))

    def arrives_open(p):
        est = km(block.lat, block.lon, p.lat, p.lon) * 1300 / 60
        return is_open(p, now + timedelta(minutes=est))

    pick = (next((p for p in near if arrives_open(p) and is_open(p, heat_at)), None)
            or next((p for p in near if is_open(p, heat_at)), None)
            or next((p for p in near if arrives_open(p)), None))
    if not pick:
        return None
    minutes, metres, steps = _walk(block, pick)
    mode = "walking" if minutes <= RULES["max_walk_minutes"] else "transit"
    link = "https://www.google.com/maps/dir/?" + urlencode({
        "api": 1, "origin": f"{block.lat},{block.lon}",
        "destination": f"{pick.lat},{pick.lon}", "travelmode": mode})
    return Route(pick.name, minutes, metres, link, "" if arrives_open(pick) else pick.opens, steps)
