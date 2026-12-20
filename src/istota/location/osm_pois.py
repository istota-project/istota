"""Named OpenStreetMap features near a stop: grid cells, the Overpass request,
parsing, and the cell cache shared by every user in the framework database.

Place suggestions ask Overpass for every named amenity, shop, leisure, tourism
(and a few more) feature in a fixed grid cell rather than around the stop's
own coordinate, so the provider learns an area, never a position, and one
user's answer serves the next. Only the scheduler's pass calls `fetch_cell`
(through `ensure_cells`); every read path reads the stored suggestions.

Nothing here logs a coordinate, a cell key or a POI name.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Literal

import httpx

from istota import __version__

CELL_DEG = 0.0025
_CELLS_AROUND = round(360 / CELL_DEG)
MAX_ABS_LAT = 85.0
METRES_PER_DEGREE = 111_320

CATEGORY_KEYS = (
    "amenity", "shop", "leisure", "tourism", "healthcare", "office", "craft", "historic",
)

EXCLUDED_CATEGORIES = frozenset(
    [f"amenity={v}" for v in (
        "bench", "waste_basket", "waste_disposal", "recycling", "post_box", "letter_box",
        "telephone", "vending_machine", "bicycle_parking", "motorcycle_parking",
        "parking_space", "parking_entrance", "drinking_water", "toilets", "shower", "clock",
        "atm", "fountain", "grit_bin", "hunting_stand", "loading_dock", "bbq", "water_point",
        "compressed_air", "ticket_validator", "payment_terminal",
    )]
    + [f"leisure={v}" for v in ("picnic_table", "firepit", "bleachers", "slipway")]
    + [f"tourism={v}" for v in ("information", "artwork")]
    + [f"historic={v}" for v in (
        "memorial", "wayside_cross", "wayside_shrine", "boundary_stone", "milestone",
    )]
)

MAX_RESPONSE_BYTES = 16 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 30.0
MAX_TEXT_CHARS = 200
RATE_LIMITED_STATUSES = frozenset({429, 503, 504})
DEFAULT_CELL_TTL_DAYS = 90
MAX_BACKOFF = timedelta(hours=24)

_OSM_TYPES = ("node", "way", "relation")

CellStatus = Literal["fresh", "stale", "missing", "backoff"]


@dataclass(frozen=True)
class Poi:
    osm_type: str
    osm_id: int
    lat: float
    lon: float
    name: str
    category: str
    brand: str | None
    cuisine: str | None
    address: str | None


class FetchError(Exception):
    """A fetch that produced no POIs, with a fixed reason word.

    `rate_limited`, `http_<status>`, `unreachable`, `too_large`, `bad_response`.
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class PassBudget:
    """The Overpass requests one pass may still make, shared across users.

    Spent per request, failed or not. A `rate_limited` answer stops fetching
    for the rest of the pass; ranking from the cache carries on.
    """
    max_requests: int
    interval_seconds: float
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    remaining: int = field(init=False)
    rate_limited: bool = field(default=False, init=False)
    fetched: int = field(default=0, init=False)
    failed: int = field(default=0, init=False)
    reasons: Counter = field(default_factory=Counter, init=False)
    _last_request_at: float | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.remaining = max(0, int(self.max_requests))

    @property
    def can_fetch(self) -> bool:
        return self.remaining > 0 and not self.rate_limited

    def take(self) -> None:
        """Spend one request, waiting out the spacing since the previous one."""
        if self._last_request_at is not None:
            wait = self.interval_seconds - (self.clock() - self._last_request_at)
            if wait > 0:
                self.sleep(wait)
        self.remaining -= 1
        self._last_request_at = self.clock()


# ---------------------------------------------------------------------------
# Cells
# ---------------------------------------------------------------------------


def _wrap_lon_index(index: int) -> int:
    half = _CELLS_AROUND // 2
    return ((index + half) % _CELLS_AROUND) - half


def _key(lat_idx: int, lon_idx: int) -> str:
    return f"{lat_idx}:{_wrap_lon_index(lon_idx)}"


def cell_key(lat: float, lon: float) -> str:
    return _key(math.floor(lat / CELL_DEG), math.floor(lon / CELL_DEG))


def cell_bbox(key: str) -> tuple[float, float, float, float]:
    """`(south, west, north, east)` of a cell key."""
    parts = key.split(":")
    if len(parts) != 2:
        raise ValueError("cell key is not lat:lon")
    lat_idx, lon_idx = int(parts[0]), int(parts[1])
    return (
        round(lat_idx * CELL_DEG, 7),
        round(lon_idx * CELL_DEG, 7),
        round((lat_idx + 1) * CELL_DEG, 7),
        round((lon_idx + 1) * CELL_DEG, 7),
    )


def cells_for_circle(lat: float, lon: float, radius_m: float) -> list[str]:
    """Every cell the circle's bounding box touches; none beyond 85 degrees.

    Longitude indices wrap, so a box crossing the antimeridian takes cells on
    both sides of it.
    """
    if not (math.isfinite(lat) and math.isfinite(lon)) or abs(lat) > MAX_ABS_LAT:
        return []
    dlat = radius_m / METRES_PER_DEGREE
    dlon = radius_m / (METRES_PER_DEGREE * math.cos(math.radians(lat)))
    south_idx = math.floor(max(-90.0, lat - dlat) / CELL_DEG)
    north_idx = math.floor(min(90.0, lat + dlat) / CELL_DEG)
    west_idx = math.floor((lon - dlon) / CELL_DEG)
    east_idx = min(math.floor((lon + dlon) / CELL_DEG), west_idx + _CELLS_AROUND - 1)
    keys: list[str] = []
    for lat_idx in range(south_idx, north_idx + 1):
        for lon_idx in range(west_idx, east_idx + 1):
            key = _key(lat_idx, lon_idx)
            if key not in keys:
                keys.append(key)
    return keys


# ---------------------------------------------------------------------------
# Request and parse
# ---------------------------------------------------------------------------


def overpass_query(bbox: tuple[float, float, float, float]) -> str:
    south, west, north, east = bbox
    box = f"({south:.7f},{west:.7f},{north:.7f},{east:.7f})"
    lines = [f'  nwr["name"]["{key}"]{box};' for key in CATEGORY_KEYS]
    return (
        "[out:json][timeout:25][maxsize:16777216];\n(\n"
        + "\n".join(lines)
        + "\n);\nout center tags;\n"
    )


def _user_agent(contact: str) -> str:
    agent = f"istota/{__version__} place-suggestions"
    contact = _clean_text(contact)
    if contact:
        agent += f" (+{contact})"
    return agent


def fetch_cell(cfg, key: str, *, client: httpx.Client | None = None) -> list[Poi]:
    """One Overpass request for one cell; raises `FetchError` with a reason word.

    `cfg` is a `PlaceSuggestionsConfig`. The URL is the operator's, so it is
    not put through `sandbox/guarded_http.py`; no redirect is followed.
    """
    query = overpass_query(cell_bbox(key))
    headers = {"User-Agent": _user_agent(cfg.user_agent_contact)}
    owned = client is None
    if client is None:
        client = httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=False)
    try:
        body = _post(client, cfg.overpass_url, query, headers)
    finally:
        if owned:
            client.close()
    return parse_elements(_elements_of(body))


def _post(client: httpx.Client, url: str, query: str, headers: dict) -> bytes:
    # httpx's timeout is per read, so a server sending a byte at a time could
    # hold the background pass far past it without this overall deadline.
    deadline = time.monotonic() + REQUEST_TIMEOUT_SECONDS
    try:
        with client.stream(
            "POST", url, data={"data": query}, headers=headers,
            timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=False,
        ) as response:
            if response.status_code in RATE_LIMITED_STATUSES:
                raise FetchError("rate_limited")
            if response.status_code != 200:
                raise FetchError(f"http_{response.status_code}")
            declared = response.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
                raise FetchError("too_large")
            chunks: list[bytes] = []
            size = 0
            for chunk in response.iter_bytes():
                if time.monotonic() > deadline:
                    raise FetchError("unreachable")
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise FetchError("too_large")
                chunks.append(chunk)
            return b"".join(chunks)
    except httpx.TransportError:
        raise FetchError("unreachable") from None
    except httpx.HTTPError:
        raise FetchError("bad_response") from None
    except (httpx.InvalidURL, UnicodeEncodeError):
        raise FetchError("bad_config") from None


def _elements_of(body: bytes) -> list:
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise FetchError("bad_response") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("elements"), list):
        raise FetchError("bad_response")
    remark = payload.get("remark")
    if isinstance(remark, str) and "runtime error" in remark.lower():
        raise FetchError("bad_response")
    return payload["elements"]


def _clean_text(value: object) -> str:
    """Somebody else's text, made one plain line of at most `MAX_TEXT_CHARS`."""
    if not isinstance(value, str):
        return ""
    kept = []
    for char in value:
        category = unicodedata.category(char)
        if category == "Cc":
            kept.append(" ")
        elif category != "Cf":
            kept.append(char)
    return " ".join("".join(kept).split())[:MAX_TEXT_CHARS]


def _optional_text(value: object) -> str | None:
    return _clean_text(value) or None


def _coordinate(value: object, limit: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or abs(number) > limit:
        return None
    return number


def _category(tags: dict) -> str | None:
    for key in CATEGORY_KEYS:
        value = _clean_text(tags.get(key))
        if value:
            return f"{key}={value}"
    return None


def parse_elements(elements: Iterable) -> list[Poi]:
    pois: list[Poi] = []
    for element in elements:
        if not isinstance(element, dict):
            continue
        osm_type = element.get("type")
        osm_id = element.get("id")
        if osm_type not in _OSM_TYPES or isinstance(osm_id, bool) or not isinstance(osm_id, int):
            continue
        where = element if osm_type == "node" else element.get("center")
        if not isinstance(where, dict):
            continue
        lat = _coordinate(where.get("lat"), 90.0)
        lon = _coordinate(where.get("lon"), 180.0)
        tags = element.get("tags")
        if lat is None or lon is None or not isinstance(tags, dict):
            continue
        name = _clean_text(tags.get("name"))
        category = _category(tags)
        if not name or category is None or category in EXCLUDED_CATEGORIES:
            continue
        street = _clean_text(tags.get("addr:street"))
        number = _clean_text(tags.get("addr:housenumber"))
        address = " ".join(part for part in (street, number) if part) or None
        pois.append(Poi(
            osm_type=osm_type, osm_id=osm_id, lat=lat, lon=lon, name=name, category=category,
            brand=_optional_text(tags.get("brand")), cuisine=_optional_text(tags.get("cuisine")),
            address=address,
        ))
    return pois


# ---------------------------------------------------------------------------
# Cache store (framework istota.db)
# ---------------------------------------------------------------------------


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def cell_status(
    conn: sqlite3.Connection, key: str, now: datetime, *, ttl_days: int = DEFAULT_CELL_TTL_DAYS,
) -> CellStatus:
    """`fresh` within the TTL, `backoff` while a failure's retry time is ahead,
    `stale` with old data, `missing` with none. A cell in backoff may still
    hold data from an earlier fetch; `cell_has_data` says which."""
    row = conn.execute(
        "SELECT fetched_at, retry_after FROM osm_poi_cells WHERE cell_key = ?", (key,),
    ).fetchone()
    if row is None:
        return "missing"
    fetched_at = _parse_iso(row[0])
    if fetched_at is not None and now - fetched_at < timedelta(days=ttl_days):
        return "fresh"
    retry_after = _parse_iso(row[1])
    if retry_after is not None and retry_after > now:
        return "backoff"
    return "stale" if fetched_at is not None else "missing"


def cell_has_data(conn: sqlite3.Connection, key: str) -> bool:
    row = conn.execute(
        "SELECT fetched_at FROM osm_poi_cells WHERE cell_key = ?", (key,),
    ).fetchone()
    return row is not None and row[0] is not None


def replace_cell(conn: sqlite3.Connection, key: str, pois: list[Poi], now: datetime) -> None:
    """Replace a cell's rows and mark it fetched, in one committed transaction."""
    with conn:
        conn.execute("DELETE FROM osm_pois WHERE cell_key = ?", (key,))
        conn.executemany(
            """INSERT OR REPLACE INTO osm_pois
               (cell_key, osm_type, osm_id, lat, lon, name, category, brand, cuisine, address)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (key, p.osm_type, p.osm_id, p.lat, p.lon, p.name, p.category,
                 p.brand, p.cuisine, p.address)
                for p in pois
            ],
        )
        conn.execute(
            """INSERT INTO osm_poi_cells
               (cell_key, fetched_at, poi_count, failures, last_error, retry_after)
               VALUES (?, ?, ?, 0, NULL, NULL)
               ON CONFLICT(cell_key) DO UPDATE SET
                 fetched_at = excluded.fetched_at, poi_count = excluded.poi_count,
                 failures = 0, last_error = NULL, retry_after = NULL""",
            (key, _iso(now), len(pois)),
        )


def record_cell_failure(conn: sqlite3.Connection, key: str, reason: str, now: datetime) -> None:
    """Record a failed fetch, keeping the cell's rows. Commits.

    Backoff is `min(24h, 1h * 2**(failures-1))`. `rate_limited` is the
    provider's state rather than the cell's, so it records the reason only.
    """
    with conn:
        conn.execute(
            "INSERT INTO osm_poi_cells (cell_key) VALUES (?) ON CONFLICT(cell_key) DO NOTHING",
            (key,),
        )
        if reason == "rate_limited":
            conn.execute(
                "UPDATE osm_poi_cells SET last_error = ? WHERE cell_key = ?", (reason, key),
            )
            return
        row = conn.execute(
            "SELECT failures FROM osm_poi_cells WHERE cell_key = ?", (key,),
        ).fetchone()
        failures = int(row[0] or 0) + 1
        delay = min(MAX_BACKOFF, timedelta(hours=2 ** min(failures - 1, 5)))
        conn.execute(
            """UPDATE osm_poi_cells SET failures = ?, last_error = ?, retry_after = ?
               WHERE cell_key = ?""",
            (failures, reason, _iso(now + delay), key),
        )


def pois_for_cells(conn: sqlite3.Connection, keys: Iterable[str]) -> list[Poi]:
    """The cached POIs of `keys`, one per `(osm_type, osm_id)`."""
    keys = list(dict.fromkeys(keys))
    rows: list = []
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        marks = ",".join("?" * len(chunk))
        rows.extend(conn.execute(
            f"""SELECT osm_type, osm_id, lat, lon, name, category, brand, cuisine, address
                FROM osm_pois WHERE cell_key IN ({marks})""",
            chunk,
        ).fetchall())
    seen: dict[tuple[str, int], Poi] = {}
    for row in rows:
        poi = Poi(*tuple(row))
        seen.setdefault((poi.osm_type, poi.osm_id), poi)
    return sorted(seen.values(), key=lambda p: (p.osm_type, p.osm_id))


def ensure_cells(
    conn: sqlite3.Connection,
    cfg,
    keys: Iterable[str],
    budget: PassBudget,
    *,
    now: datetime | None = None,
    fetch: Callable | None = None,
) -> bool:
    """Fetch the missing or stale cells among `keys` the budget allows.

    True when every key has data afterwards, from this pass or an earlier one.
    `fetch(cfg, key)` defaults to `fetch_cell`; tests pass a fake.
    """
    now = now or datetime.now(timezone.utc)
    fetch = fetch or fetch_cell
    complete = True
    for key in dict.fromkeys(keys):
        status = cell_status(conn, key, now, ttl_days=cfg.cell_ttl_days)
        if status == "fresh":
            continue
        has_data = status == "stale" or (status == "backoff" and cell_has_data(conn, key))
        if status == "backoff" or not budget.can_fetch:
            complete = complete and has_data
            continue
        budget.take()
        try:
            pois = fetch(cfg, key)
        except FetchError as exc:
            budget.reasons[exc.reason] += 1
            if exc.reason == "rate_limited":
                budget.rate_limited = True
            else:
                budget.failed += 1
            record_cell_failure(conn, key, exc.reason, now)
            complete = complete and has_data
            continue
        replace_cell(conn, key, pois, now)
        budget.fetched += 1
    return complete
