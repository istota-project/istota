"""Ranking the OpenStreetMap features near a stop into place suggestions.

A phone fix indoors is tens of metres off and a high street holds dozens of
named features within 100 m, so the answer is a short ranked list with a
confidence word, never a fact. Distance decides most of the score; a stop far
shorter or longer than the kind of place usually takes halves it.

Pure: no database, no network, no logging.
"""

from __future__ import annotations

import math
from typing import Iterable

from istota.geo import haversine
from istota.location.osm_pois import Poi

SIGMA_M = 40.0
SCORE_FLOOR = 0.15
MAX_CANDIDATES = 5
LIKELY_SCORE = 0.6
LIKELY_MARGIN = 2.0

# First guesses, (min, max) minutes with None for no bound; the dry run
# (scripts/place_suggestions_dry_run.py) is where these get real values.
CATEGORY_DWELL_MINUTES: dict[str, tuple[int | None, int | None]] = {
    "amenity=fuel": (0, 20),
    "amenity=fast_food": (5, 60),
    "amenity=cafe": (10, 180),
    "amenity=restaurant": (20, 240),
    "amenity=bar": (20, 360),
    "amenity=pub": (20, 360),
    "amenity=cinema": (60, 240),
    "amenity=theatre": (60, 240),
    "amenity=pharmacy": (0, 30),
    "amenity=school": (60, None),
    "amenity=university": (60, None),
    "shop=*": (0, 120),
    "shop=supermarket": (5, 120),
    "leisure=fitness_centre": (20, 180),
    "office=*": (60, None),
}


def dwell_range(category: str) -> tuple[int | None, int | None] | None:
    """The category's own range, else its key's `key=*` default, else None."""
    if category in CATEGORY_DWELL_MINUTES:
        return CATEGORY_DWELL_MINUTES[category]
    key = category.split("=", 1)[0]
    return CATEGORY_DWELL_MINUTES.get(f"{key}=*")


def _dwell_fits(category: str, duration_minutes: float | None) -> bool:
    bounds = dwell_range(category)
    if bounds is None or duration_minutes is None:
        return True
    low, high = bounds
    if low is not None and duration_minutes < low:
        return False
    if high is not None and duration_minutes > high:
        return False
    return True


def rank_candidates(
    stop: dict, pois: Iterable[Poi], *, search_radius_m: float,
) -> tuple[list[dict], str | None]:
    """Up to five candidates for `stop`, best first, and `likely` / `possible`.

    `stop` needs `lat`, `lon` and `duration_minutes` (None for unknown).
    A feature cached under two cells is counted once. No candidate above
    `SCORE_FLOOR` is `([], None)`.
    """
    seen: set[tuple[str, int]] = set()
    scored: list[tuple[float, float, Poi]] = []
    for poi in pois:
        identity = (poi.osm_type, poi.osm_id)
        if identity in seen:
            continue
        seen.add(identity)
        distance = haversine(stop["lat"], stop["lon"], poi.lat, poi.lon)
        if distance > search_radius_m:
            continue
        score = math.exp(-0.5 * (distance / SIGMA_M) ** 2)
        if not _dwell_fits(poi.category, stop.get("duration_minutes")):
            score *= 0.5
        if score < SCORE_FLOOR:
            continue
        scored.append((score, distance, poi))

    scored.sort(key=lambda item: (-item[0], item[1], item[2].name, item[2].osm_type, item[2].osm_id))
    top = scored[:MAX_CANDIDATES]
    if not top:
        return [], None

    best = top[0][0]
    alone_or_clear = len(top) == 1 or best >= LIKELY_MARGIN * top[1][0]
    confidence = "likely" if best >= LIKELY_SCORE and alone_or_clear else "possible"

    candidates = []
    for score, distance, poi in top:
        candidates.append({
            "osm_type": poi.osm_type,
            "osm_id": poi.osm_id,
            "name": poi.name,
            "category": poi.category,
            "brand": poi.brand,
            "cuisine": poi.cuisine,
            "address": poi.address,
            "lat": poi.lat,
            "lon": poi.lon,
            "distance_m": int(round(distance)),
            "score": round(score, 2),
        })
    return candidates, confidence
