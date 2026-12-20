"""`scripts/place_suggestions_dry_run.py` over a synthetic location.db with a fake fetch.

Made-up coordinates near 0.5N 0.5E and invented POI names throughout.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from istota.location import db as location_db
from istota.location import osm_pois
from istota.location.osm_pois import Poi

REPO = Path(__file__).resolve().parent.parent
DEG = 1 / 111_195  # one metre of latitude, by haversine's earth radius

HOME = (0.50, 0.50)
CAFE_STOP = (0.52, 0.50)
SHORT_STOP = (0.54, 0.50)
DISMISSED_STOP = (0.56, 0.50)
EMPTY_STOP = (0.58, 0.50)

POIS = [
    Poi("node", 101, CAFE_STOP[0] + 15 * DEG, 0.50, "Corner Cafe", "amenity=cafe",
        None, "coffee_shop", "Sample Street 1"),
    Poi("node", 102, CAFE_STOP[0] - 70 * DEG, 0.50, "Gift Corner", "shop=gift",
        None, None, None),
    Poi("node", 103, SHORT_STOP[0], 0.50, "Quick Kiosk", "shop=kiosk", None, None, None),
    Poi("node", 104, DISMISSED_STOP[0], 0.50, "Hidden Bistro", "amenity=restaurant",
        None, None, None),
]


def _load_script():
    name = "place_suggestions_dry_run_under_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, REPO / "scripts" / "place_suggestions_dry_run.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


dry_run = _load_script()


class FakeOverpass:
    """Answers a cell with the POIS inside its box; records each key asked."""

    def __init__(self, fail_with: str | None = None):
        self.calls: list[str] = []
        self.fail_with = fail_with

    def __call__(self, cfg, key):
        self.calls.append(key)
        if self.fail_with:
            raise osm_pois.FetchError(self.fail_with)
        south, west, north, east = osm_pois.cell_bbox(key)
        return [p for p in POIS if south <= p.lat < north and west <= p.lon < east]


def _stay(conn, lat, lon, day, start, minutes, step=5):
    hour, minute = map(int, start.split(":"))
    for offset in range(0, minutes + 1, step):
        total = hour * 60 + minute + offset
        location_db.insert_ping(
            conn, f"{day}T{total // 60:02d}:{total % 60:02d}:00Z", lat, lon, accuracy=8.0,
        )


def _move(conn, from_lat, day, start, count=5):
    hour, minute = map(int, start.split(":"))
    for n in range(count):
        total = hour * 60 + minute + 3 * n
        location_db.insert_ping(
            conn, f"{day}T{total // 60:02d}:{total % 60:02d}:00Z",
            from_lat + 0.003 * (n + 1), 0.50, accuracy=10.0, speed=10.0,
            activity_type="automotive",
        )


@pytest.fixture
def loc_db(tmp_path):
    path = tmp_path / "location.db"
    location_db.init_db(path)
    with location_db.connect(path) as conn:
        location_db.add_place(conn, "Home Base", *HOME, radius_meters=100)
        location_db.dismiss_cluster(conn, *DISMISSED_STOP, 150)
        day = "2026-03-08"
        _stay(conn, *HOME, day, "08:00", 55)
        _move(conn, HOME[0], day, "09:00")
        _stay(conn, *CAFE_STOP, day, "09:30", 30)
        _move(conn, CAFE_STOP[0], day, "10:05")
        _stay(conn, *SHORT_STOP, day, "10:30", 6, step=2)
        _move(conn, SHORT_STOP[0], day, "10:40")
        _stay(conn, *DISMISSED_STOP, day, "11:00", 40)
        _move(conn, DISMISSED_STOP[0], day, "11:45")
        _stay(conn, *EMPTY_STOP, day, "12:10", 40)
        # The next day: the same cafe again, so its cells come from the cache.
        _stay(conn, *CAFE_STOP, "2026-03-09", "14:00", 30)
        conn.commit()
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run(loc_db, tmp_path, *extra, fetch=None, json_out=True):
    out, err = io.StringIO(), io.StringIO()
    argv = [
        "--db", str(loc_db), "--tz", "UTC",
        "--since", "2026-03-08", "--until", "2026-03-09",
        "--cache", str(tmp_path / "cache.sqlite"),
        *(["--json"] if json_out else []),
        *extra,
    ]
    code = dry_run.main(argv, fetch=fetch, sleep=lambda _s: None, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


class TestDryRun:
    def test_suggests_the_cafe_and_skips_the_rest(self, loc_db, tmp_path):
        fake = FakeOverpass()
        code, out, err = _run(loc_db, tmp_path, fetch=fake)

        assert code == 0, err
        doc = json.loads(out)
        stops = doc["stops"]
        assert [(s["day"], s["status"]) for s in stops] == [
            ("2026-03-08", "suggested"),
            ("2026-03-08", "no_candidates"),
            ("2026-03-09", "suggested"),
        ]
        cafe = stops[0]
        assert cafe["arrived"] == "09:30"
        assert cafe["duration_minutes"] >= 30
        assert cafe["confidence"] == "likely"
        assert [c["name"] for c in cafe["candidates"]] == ["Corner Cafe", "Gift Corner"]
        assert cafe["candidates"][0]["distance_m"] == 15
        assert (cafe["lat"], cafe["lon"]) == (round(CAFE_STOP[0], 5), CAFE_STOP[1])
        assert stops[1]["lat"] == round(EMPTY_STOP[0], 5)

        summary = doc["summary"]
        assert summary["days"] == 2
        assert summary["candidate_stops"] == 3
        assert summary["stops_with_suggestions"] == 2
        assert summary["likely"] == 2
        assert summary["possible"] == 0
        assert summary["no_candidates"] == 1
        assert summary["skipped_missing_cells"] == 0
        assert summary["cells_fetched"] == len(set(fake.calls)) == len(fake.calls)
        # The second day's cafe stop is served by the first day's cells.
        assert summary["cells_from_cache"] == 0
        assert summary["fetch_errors"] == {}
        assert "request 1" in err

    def test_second_run_makes_no_requests(self, loc_db, tmp_path):
        _run(loc_db, tmp_path, fetch=FakeOverpass())
        again = FakeOverpass()
        code, out, _err = _run(loc_db, tmp_path, fetch=again)

        assert code == 0
        assert again.calls == []
        doc = json.loads(out)
        assert doc["summary"]["cells_fetched"] == 0
        assert doc["summary"]["cells_from_cache"] > 0
        assert doc["summary"]["stops_with_suggestions"] == 2

    def test_location_db_is_not_written(self, loc_db, tmp_path):
        before = _sha(loc_db)
        _run(loc_db, tmp_path, fetch=FakeOverpass())
        assert _sha(loc_db) == before

    def test_opens_the_db_read_only(self, loc_db, tmp_path, monkeypatch):
        seen = []
        real_connect = sqlite3.connect

        def recording(target, *args, **kwargs):
            seen.append((str(target), kwargs.get("uri", False)))
            return real_connect(target, *args, **kwargs)

        monkeypatch.setattr(dry_run.sqlite3, "connect", recording)
        _run(loc_db, tmp_path, fetch=FakeOverpass())
        loc_opens = [t for t, _uri in seen if "location.db" in t]
        assert loc_opens and all(t.endswith("?mode=ro") for t in loc_opens)

    def test_budget_of_zero_skips_stops_with_missing_cells(self, loc_db, tmp_path):
        fake = FakeOverpass()
        code, out, _err = _run(loc_db, tmp_path, "--max-requests", "0", fetch=fake)

        assert code == 0
        assert fake.calls == []
        summary = json.loads(out)["summary"]
        assert summary["skipped_missing_cells"] == 3
        assert summary["stops_with_suggestions"] == 0
        assert summary["requests_made"] == 0

    def test_rate_limited_stops_fetching_and_is_counted(self, loc_db, tmp_path):
        fake = FakeOverpass(fail_with="rate_limited")
        code, out, err = _run(loc_db, tmp_path, fetch=fake)

        assert code == 0
        assert len(fake.calls) == 1
        summary = json.loads(out)["summary"]
        assert summary["rate_limited"] is True
        assert summary["fetch_errors"] == {"rate_limited": 1}
        assert summary["skipped_missing_cells"] == 3
        assert "failed: rate_limited" in err

    def test_min_dwell_admits_the_short_stop(self, loc_db, tmp_path):
        code, out, _err = _run(loc_db, tmp_path, "--min-dwell", "5", fetch=FakeOverpass())

        assert code == 0
        names = [
            c["name"] for s in json.loads(out)["stops"] for c in s["candidates"]
        ]
        assert "Quick Kiosk" in names
        assert "Hidden Bistro" not in names

    def test_table_names_candidates_and_the_summary(self, loc_db, tmp_path):
        code, out, _err = _run(loc_db, tmp_path, fetch=FakeOverpass(), json_out=False)

        assert code == 0
        assert "2026-03-08  09:30-" in out
        assert "Corner Cafe (amenity=cafe, 15 m," in out
        assert "(no candidates)" in out
        assert "summary:" in out
        assert "stops with suggestions: 2" in out
        assert "fetch errors: none" in out


class TestArguments:
    def test_the_cache_defaults_to_beside_the_db(self, loc_db, tmp_path, monkeypatch):
        elsewhere = tmp_path / "cwd"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        out, err = io.StringIO(), io.StringIO()
        argv = ["--db", str(loc_db), "--tz", "UTC", "--since", "2026-03-08",
                "--until", "2026-03-09", "--json"]
        code = dry_run.main(argv, fetch=FakeOverpass(), sleep=lambda _s: None, out=out, err=err)
        assert code == 0
        assert (loc_db.parent / dry_run.CACHE_NAME).is_file()
        assert list(elsewhere.iterdir()) == []

    def test_help_says_coordinates_are_printed(self, capsys):
        with pytest.raises(SystemExit) as exc:
            dry_run.main(["--help"])
        assert exc.value.code == 0
        assert "prints stop coordinates" in capsys.readouterr().out

    def test_unknown_timezone_is_refused(self, loc_db, tmp_path):
        err = io.StringIO()
        code = dry_run.main(
            ["--db", str(loc_db), "--tz", "Nowhere/Invented"], err=err, out=io.StringIO(),
        )
        assert code == 2
        assert "unknown timezone" in err.getvalue()

    def test_missing_db_is_refused(self, tmp_path):
        err = io.StringIO()
        code = dry_run.main(
            ["--db", str(tmp_path / "absent.db"), "--tz", "UTC"], err=err, out=io.StringIO(),
        )
        assert code == 1
        assert not (tmp_path / "absent.db").exists()

    def test_until_without_since_is_refused(self, loc_db):
        err = io.StringIO()
        code = dry_run.main(
            ["--db", str(loc_db), "--tz", "UTC", "--until", "2026-03-09"],
            err=err, out=io.StringIO(),
        )
        assert code == 2

    @pytest.mark.parametrize("flag, value", [
        ("--interval", "0.5"),
        ("--radius", "400"),
        ("--days", "0"),
    ])
    def test_out_of_range_values_are_refused(self, loc_db, flag, value):
        with pytest.raises(SystemExit) as exc:
            dry_run.main(["--db", str(loc_db), "--tz", "UTC", flag, value],
                         err=io.StringIO(), out=io.StringIO())
        assert exc.value.code == 2

    def test_non_http_overpass_url_is_refused(self, loc_db):
        err = io.StringIO()
        code = dry_run.main(
            ["--db", str(loc_db), "--tz", "UTC", "--overpass-url", "file:///etc/hosts"],
            err=err, out=io.StringIO(),
        )
        assert code == 2

    def test_days_window_ends_today(self):
        args = dry_run.build_parser().parse_args(["--db", "x", "--tz", "UTC", "--days", "3"])
        from datetime import date
        assert dry_run._days(args, date(2026, 3, 9)) == ["2026-03-07", "2026-03-08", "2026-03-09"]
