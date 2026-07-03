"""Cached, polite geocoding via OpenStreetMap Nominatim (free, ODbL).

Used to give Areal objects an approximate position (they publish no coordinates).
Results — hits and misses — are cached in the DB so we never re-query the same
place, and lookups honour Nominatim's ~1 request/second usage policy.
"""

from __future__ import annotations

import time
from typing import Optional

import httpx

from .db import Database

NOMINATIM = "https://nominatim.openstreetmap.org/search"
_last_request = 0.0
# Rough bounds of Sweden — reject nonsense hits (e.g. a same-named place abroad).
_SE_BOUNDS = (55.0, 10.0, 69.5, 24.5)  # s, w, n, e


def _throttle(min_interval: float = 1.1) -> None:
    global _last_request
    dt = time.monotonic() - _last_request
    if dt < min_interval:
        time.sleep(min_interval - dt)
    _last_request = time.monotonic()


def _nominatim(query: str, user_agent: str) -> Optional[tuple[float, float]]:
    _throttle()
    try:
        resp = httpx.get(
            NOMINATIM,
            params={"q": query, "format": "json", "limit": 1, "countrycodes": "se"},
            headers={"User-Agent": user_agent, "Accept-Language": "sv"},
            timeout=30.0,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return None
    if not data:
        return None
    try:
        lat = float(data[0]["lat"])
        lon = float(data[0]["lon"])
    except (KeyError, ValueError, IndexError):
        return None
    s, w, n, e = _SE_BOUNDS
    if not (s <= lat <= n and w <= lon <= e):
        return None
    return (lat, lon)


def geocode(db: Database, query: str, user_agent: str) -> Optional[tuple[float, float]]:
    """Geocode a free-text query to (lat, lon), using the DB cache. Caches misses too."""
    query = query.strip()
    if not query:
        return None
    if db.geocode_known(query):
        return db.get_geocode(query)
    result = _nominatim(query, user_agent)
    db.set_geocode(query, result[0] if result else None, result[1] if result else None)
    db.conn.commit()
    return result


def geocode_place(
    db: Database, area: Optional[str], municipality: Optional[str], user_agent: str
) -> Optional[tuple[float, float]]:
    """Best-effort: try '<area>, <kommun>, Sweden', then '<kommun>, Sweden'."""
    muni = (municipality or "").replace("kommun", "").strip(" ,")
    for q in (
        ", ".join(x for x in [area, muni, "Sweden"] if x),
        ", ".join(x for x in [muni, "Sweden"] if x),
    ):
        if not q or q == "Sweden":
            continue
        hit = geocode(db, q, user_agent)
        if hit:
            return hit
    return None
