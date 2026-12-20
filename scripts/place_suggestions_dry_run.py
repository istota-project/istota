#!/usr/bin/env python3
"""What place suggestions would say for a copy of one user's location.db.

For each stop of at least --min-dwell minutes that is not at or near a saved
place or inside a dismissed zone, this looks up named OpenStreetMap features
around it and prints the ranked candidates and a confidence, the way the
scheduler's pass will once it exists. It is for judging whether the
suggestions are any good, and for tuning the constants in
istota/location/poi_rank.py, before the rest is built.

The location.db is opened strictly read-only (a mode=ro SQLite URI) and
nothing is written to it. Run it on a copy, on your own machine.

Features come from Overpass (--overpass-url), one request per ~280 m grid
cell, spaced by --interval seconds and capped at --max-requests per run. The
answers are kept in a separate SQLite file (--cache) that persists between
runs, so a second run asks again only for cells it has not fetched yet; a run
cut short by the cap carries on from there. Pass --max-requests 0 to rank
from the cache alone.

The output prints stop coordinates, times and place names. It is the
operator's own location data: do not paste it anywhere public.

Keep the copy, the cache and any output outside a repository checkout: the
cache's cell keys alone show which areas were visited. The cache defaults to
a file beside --db for that reason.

Usage:
  uv run python scripts/place_suggestions_dry_run.py --db ~/tmp/location.db --tz Europe/Berlin
  uv run python scripts/place_suggestions_dry_run.py --db ~/tmp/location.db --tz Europe/Berlin \\
      --since 2026-06-01 --until 2026-06-30 --json > ~/tmp/suggestions.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, TextIO
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from istota import db as framework_db
from istota.config import PlaceSuggestionsConfig
from istota.lib.timezones import is_valid_timezone
from istota.location import osm_pois
from istota.location.logic import day_stops, excluded_by_places_or_dismissed
from istota.location.poi_rank import rank_candidates

CACHE_NAME = "place_suggestions_cache.sqlite"
DEFAULT_MAX_REQUESTS = 60
MIN_INTERVAL_SECONDS = 1.0
SAVED_SOURCES = ("saved_place", "saved_place_proximity")


def _int_between(low: int, high: int) -> Callable[[str], int]:
    def parse(value: str) -> int:
        try:
            number = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"not a whole number: {value!r}") from None
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f"must be between {low} and {high}")
        return number
    return parse


def _interval(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if not number >= MIN_INTERVAL_SECONDS:
        raise argparse.ArgumentTypeError(f"must be at least {MIN_INTERVAL_SECONDS}")
    return number


def _day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r}") from None


def build_parser() -> argparse.ArgumentParser:
    defaults = PlaceSuggestionsConfig()
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--db", required=True, help="path to a copy of the user's location.db")
    p.add_argument("--tz", required=True, help="the user's timezone, e.g. Europe/Berlin")
    window = p.add_mutually_exclusive_group()
    window.add_argument("--days", type=_int_between(1, 366), default=None,
                        help="the last N local days, today included (default 14)")
    window.add_argument("--since", type=_day, help="first local day, YYYY-MM-DD")
    p.add_argument("--until", type=_day,
                   help="last local day, YYYY-MM-DD (with --since; default today)")
    p.add_argument("--cache", default=None,
                   help=f"SQLite file for the cell cache, kept between runs "
                        f"(default {CACHE_NAME} beside --db)")
    p.add_argument("--overpass-url", default=defaults.overpass_url,
                   help=f"Overpass interpreter URL (default {defaults.overpass_url})")
    p.add_argument("--max-requests", type=_int_between(0, 10_000), default=DEFAULT_MAX_REQUESTS,
                   help=f"Overpass requests this run may make (default {DEFAULT_MAX_REQUESTS})")
    p.add_argument("--interval", type=_interval, default=defaults.request_interval_seconds,
                   help=f"seconds between requests, at least {MIN_INTERVAL_SECONDS} "
                        f"(default {defaults.request_interval_seconds})")
    p.add_argument("--min-dwell", type=_int_between(1, 1440), default=defaults.min_dwell_minutes,
                   help=f"shortest stop considered, minutes (default {defaults.min_dwell_minutes})")
    p.add_argument("--radius", type=_int_between(10, 250), default=defaults.search_radius_m,
                   help=f"search radius around a stop, metres (default {defaults.search_radius_m})")
    p.add_argument("--merge-unnamed", action="store_true",
                   help="let consecutive unnamed stops share the name 'unknown' and merge "
                        "whatever the distance, as the day summary does with no geocoder; "
                        "by default each keeps its own label and only the 150 m rule merges")
    p.add_argument("--json", action="store_true",
                   help="one JSON document instead of the table")
    return p


def _days(args: argparse.Namespace, today: date) -> list[str]:
    if args.until is not None and args.since is None:
        raise ValueError("--until needs --since")
    if args.since is not None:
        first, last = args.since, args.until or today
    else:
        first, last = today - timedelta(days=(args.days or 14) - 1), today
    if last < first:
        raise ValueError("--until is before --since")
    return [(first + timedelta(days=n)).isoformat() for n in range((last - first).days + 1)]


def _open_read_only(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _open_cache(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    framework_db._migrate_osm_poi_cache(conn)
    conn.commit()
    return conn


def _label_each_stop(lat: float, lon: float) -> dict:
    """A geocoder stand-in giving every stop its own name, so merging falls to
    the 150 m proximity rule instead of a shared 'unknown'."""
    return {"road": f"{lat:.5f},{lon:.5f}"}


def _is_candidate(stop: dict, min_dwell: int, places: list, dismissed: list) -> bool:
    if stop.get("location_source") in SAVED_SOURCES:
        return False
    duration = stop.get("duration_minutes")
    if duration is None or duration < min_dwell:
        return False
    return not excluded_by_places_or_dismissed(stop["lat"], stop["lon"], places, dismissed)


def _progress_fetch(fetch: Callable, budget: osm_pois.PassBudget, err: TextIO, fetched_keys: set):
    count = 0

    def wrapped(cfg, key):
        nonlocal count
        count += 1
        print(f"  request {count} ({budget.remaining} left)...", end="", file=err, flush=True)
        try:
            pois = fetch(cfg, key)
        except osm_pois.FetchError as exc:
            print(f" failed: {exc.reason}", file=err, flush=True)
            raise
        fetched_keys.add(key)
        print(f" {len(pois)} named place(s)", file=err, flush=True)
        return pois

    return wrapped


def _stop_record(day: str, stop: dict) -> dict:
    return {
        "day": day,
        "arrived": stop.get("first_ts_local"),
        "departed": stop.get("last_ts_local"),
        "first_ts": stop["first_ts"],
        "last_ts": stop["last_ts"],
        "duration_minutes": stop.get("duration_minutes"),
        "ping_count": stop["ping_count"],
        "lat": round(stop["lat"], 5),
        "lon": round(stop["lon"], 5),
        "status": None,
        "confidence": None,
        "candidates": [],
    }


def _print_table(records: list[dict], summary: dict, out: TextIO) -> None:
    for r in records:
        when = f"{r['arrived']}-{r['departed']}"
        head = (
            f"{r['day']}  {when:<11}  {r['duration_minutes']:>4} min  "
            f"{(r['confidence'] or '-'):<8}  {r['lat']:.5f},{r['lon']:.5f}  "
        )
        if r["status"] == "missing_cells":
            tail = "(cells not fetched yet)"
        elif r["status"] == "no_candidates":
            tail = "(no candidates)"
        else:
            tail = " | ".join(
                f"{c['name']} ({c['category']}, {c['distance_m']} m, {c['score']:.2f})"
                for c in r["candidates"][:3]
            )
        print(head + tail, file=out)
    print("", file=out)
    print("summary:", file=out)
    for key, value in summary.items():
        if key == "fetch_errors":
            value = ", ".join(f"{k}={v}" for k, v in sorted(value.items())) or "none"
        print(f"  {key.replace('_', ' ')}: {value}", file=out)
    if summary["skipped_missing_cells"]:
        print("  (stops skipped for missing cells are ranked on the next run)", file=out)


def main(
    argv: list[str] | None = None,
    *,
    fetch: Callable | None = None,
    sleep: Callable[[float], None] = time.sleep,
    out: TextIO | None = None,
    err: TextIO | None = None,
    today: date | None = None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    args = build_parser().parse_args(argv)

    if not is_valid_timezone(args.tz):
        print(f"error: unknown timezone: {args.tz!r}", file=err)
        return 2
    url = urlsplit(args.overpass_url)
    if url.scheme not in ("http", "https") or not url.hostname:
        print("error: --overpass-url must be an http(s) URL with a host", file=err)
        return 2
    try:
        days = _days(args, today or datetime.now(ZoneInfo(args.tz)).date())
    except ValueError as exc:
        print(f"error: {exc}", file=err)
        return 2
    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"error: no such file: {db_path}", file=err)
        return 1

    cfg = PlaceSuggestionsConfig(
        overpass_url=args.overpass_url,
        min_dwell_minutes=args.min_dwell,
        search_radius_m=args.radius,
        max_requests_per_pass=args.max_requests,
        request_interval_seconds=args.interval,
    )
    budget = osm_pois.PassBudget(
        max_requests=args.max_requests, interval_seconds=args.interval, sleep=sleep,
    )
    fetched_keys: set[str] = set()
    cached_keys: set[str] = set()
    fetch_fn = _progress_fetch(fetch or osm_pois.fetch_cell, budget, err, fetched_keys)
    geocode = None if args.merge_unnamed else _label_each_stop

    records: list[dict] = []
    loc = _open_read_only(db_path)
    cache = _open_cache(Path(args.cache) if args.cache else db_path.resolve().parent / CACHE_NAME)
    try:
        try:
            places = [dict(r) for r in loc.execute(
                "SELECT id, name, lat, lon, radius_meters FROM places"
            )]
            dismissed = [dict(r) for r in loc.execute(
                "SELECT lat, lon, radius_meters FROM dismissed_clusters"
            )]
        except sqlite3.DatabaseError as exc:
            print(f"error: not a readable location.db: {exc}", file=err)
            return 1

        for n, day in enumerate(days, start=1):
            stops = day_stops(loc, day=day, tz=args.tz, saved_places=places, geocode=geocode)
            candidates_today = [
                s for s in stops if _is_candidate(s, cfg.min_dwell_minutes, places, dismissed)
            ]
            print(
                f"{day} ({n}/{len(days)}): {len(stops)} stop(s), "
                f"{len(candidates_today)} away from saved places",
                file=err, flush=True,
            )
            for stop in candidates_today:
                record = _stop_record(day, stop)
                records.append(record)
                keys = osm_pois.cells_for_circle(stop["lat"], stop["lon"], cfg.search_radius_m)
                now = datetime.now(timezone.utc)
                for key in keys:
                    if osm_pois.cell_status(cache, key, now, ttl_days=cfg.cell_ttl_days) == "fresh":
                        cached_keys.add(key)
                if keys and not osm_pois.ensure_cells(
                    cache, cfg, keys, budget, now=now, fetch=fetch_fn,
                ):
                    record["status"] = "missing_cells"
                    continue
                pois = osm_pois.pois_for_cells(cache, keys)
                candidates, confidence = rank_candidates(
                    stop, pois, search_radius_m=cfg.search_radius_m,
                )
                record["candidates"] = candidates
                record["confidence"] = confidence
                record["status"] = "suggested" if candidates else "no_candidates"
    finally:
        loc.close()
        cache.close()

    summary = {
        "days": len(days),
        "candidate_stops": len(records),
        "stops_with_suggestions": sum(r["status"] == "suggested" for r in records),
        "likely": sum(r["confidence"] == "likely" for r in records),
        "possible": sum(r["confidence"] == "possible" for r in records),
        "no_candidates": sum(r["status"] == "no_candidates" for r in records),
        "skipped_missing_cells": sum(r["status"] == "missing_cells" for r in records),
        "cells_fetched": budget.fetched,
        "cells_from_cache": len(cached_keys - fetched_keys),
        "requests_made": args.max_requests - budget.remaining,
        "rate_limited": budget.rate_limited,
        "fetch_errors": dict(budget.reasons),
    }
    if args.json:
        json.dump({"stops": records, "summary": summary}, out, indent=2, ensure_ascii=False)
        out.write("\n")
    else:
        _print_table(records, summary, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
