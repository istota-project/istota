"""`location_ping_retention_days` covers every user's points and the address caches.

The cleanup read the list of users whose location module is on, so switching
the module off kept every point for good, and the two shared address caches
were never pruned at all (#1399).
"""

import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from istota import db
from istota.config import SchedulerConfig, UserConfig
from istota.location import db as location_db
from istota.maintenance import removal_archive
from istota.scheduler import run_cleanup_checks

RETENTION_DAYS = 30


def _ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture
def config(make_config, tmp_path):
    (tmp_path / "state").mkdir()
    cfg = make_config(
        db_path=tmp_path / "state" / "istota.db",
        workspace_path=tmp_path / "workspace",
        # An ordinary directory, so a removal needs no `ismount` evidence.
        workspace_mount_path=None,
        scheduler=SchedulerConfig(
            location_ping_retention_days=RETENTION_DAYS,
            temp_file_retention_days=0,
            email_retention_days=0,
        ),
        users={
            "alice": UserConfig(),
            "bob": UserConfig(disabled_modules=["location"]),
        },
    )
    cfg.location.reconcile_enabled = False
    db.init_db(cfg.db_path)
    return cfg


def _seed_location(config, user_id: str):
    """One point past the retention, one inside it, and old rows of every other kind."""
    path = config.module_db_path(user_id, "location")
    location_db.init_db(path)
    with location_db.connect(path) as conn:
        place = location_db.add_place(conn, name="Library", lat=10.0, lon=20.0)
        conn.execute("UPDATE places SET created_at = ?", (_ago(900),))
        location_db.open_visit(conn, place, "Library", _ago(900))
        conn.execute(
            "INSERT INTO dismissed_clusters (lat, lon, radius_meters, dismissed_at) "
            "VALUES (10.0, 20.0, 100, ?)", (_ago(900),),
        )
        location_db.insert_ping(conn, "2020-01-01T00:00:00Z", 10.0, 20.0,
                                received_at=_ago(RETENTION_DAYS + 5))
        location_db.insert_ping(conn, "2020-01-02T00:00:00Z", 10.0, 20.0,
                                received_at=_ago(RETENTION_DAYS - 5))
        conn.commit()
    return path


def _counts(path) -> dict[str, int]:
    with location_db.connect(path) as conn:
        return {
            table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("location_pings", "places", "visits", "dismissed_clusters")
        }


AFTER_CLEANUP = {"location_pings": 1, "places": 1, "visits": 1, "dismissed_clusters": 1}


class TestPoints:
    def test_a_user_with_the_module_off_loses_the_same_rows_as_one_with_it_on(self, config):
        assert not config.is_module_enabled("bob", "location")
        paths = {user: _seed_location(config, user) for user in ("alice", "bob")}

        run_cleanup_checks(config)

        assert _counts(paths["alice"]) == AFTER_CLEANUP
        assert _counts(paths["bob"]) == AFTER_CLEANUP

    def test_a_database_that_cannot_be_opened_does_not_stop_the_others(self, config):
        broken = config.module_db_path("alice", "location")
        broken.parent.mkdir(parents=True)
        broken.write_bytes(b"not a database, and longer than one header" * 40)
        good = _seed_location(config, "bob")

        run_cleanup_checks(config)

        assert _counts(good) == AFTER_CLEANUP

    def test_a_path_that_cannot_be_looked_at_does_not_stop_the_others(self, config):
        good = _seed_location(config, "bob")
        real = type(config).module_db_path

        def module_db_path(self, user_id, module):
            if user_id == "alice":
                raise PermissionError(13, "Permission denied")
            return real(self, user_id, module)

        with patch.object(type(config), "module_db_path", module_db_path):
            run_cleanup_checks(config)

        assert _counts(good) == AFTER_CLEANUP

    def test_a_removed_users_databases_are_left_alone(self, config):
        """`istota user remove` archives them whole, so neither what an
        unfinished removal left behind nor an archive is pruned."""
        leftover = _seed_location(config, "carol")
        archived = _seed_location(config, "bob")
        target = removal_archive.archive_root(config.db_path) / "bob-2020-01-01" / "modules"
        target.mkdir(parents=True)
        archived.parent.rename(target / "bob")

        run_cleanup_checks(config)

        assert _counts(leftover)["location_pings"] == 2
        assert _counts(target / "bob" / "location.db")["location_pings"] == 2
        assert not archived.parent.exists()


def _seed_caches(config, rows: dict[str, object]) -> None:
    with db.get_db(config.db_path) as conn:
        for index, (label, created_at) in enumerate(rows.items()):
            db.cache_geocode(conn, label, 1.0, 2.0)
            conn.execute("UPDATE geocode_cache SET created_at = ? WHERE location_text = ?",
                         (created_at, label))
            db.cache_reverse_geocode(conn, index, 2.0, {"display_name": label})
            conn.execute("UPDATE reverse_geocode_cache SET created_at = ? WHERE display_name = ?",
                         (created_at, label))


def _cached(config) -> tuple[set[str], set[str]]:
    with db.get_db(config.db_path) as conn:
        return (
            {r[0] for r in conn.execute("SELECT location_text FROM geocode_cache")},
            {r[0] for r in conn.execute("SELECT display_name FROM reverse_geocode_cache")},
        )


class TestAddressCaches:
    def test_both_caches_follow_the_points_setting(self, config):
        iso_recent = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        iso_old = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat()
        _seed_caches(config, {
            "recent": _ago(RETENTION_DAYS - 1),
            "old": _ago(RETENTION_DAYS + 1),
            "recent iso": iso_recent,
            "old iso": iso_old,
            # Nothing says how old these are, and nothing else would ever
            # delete them. An address can be looked up again.
            "empty": "",
            "unreadable": "last tuesday",
            "epoch": 1_700_000_000,
            "future": "2999-01-01 00:00:00",
        })

        run_cleanup_checks(config)

        assert _cached(config) == ({"recent", "recent iso"}, {"recent", "recent iso"})

    def test_a_looked_up_address_is_kept_for_the_whole_period(self, config):
        """What bounds a repeated lookup: one answer lasts the full period."""
        with db.get_db(config.db_path) as conn:
            db.cache_reverse_geocode(conn, 1.0, 2.0, {"display_name": "just now"})
        for _ in range(3):
            run_cleanup_checks(config)
        assert _cached(config)[1] == {"just now"}

    def test_zero_keeps_points_and_addresses(self, config):
        config.scheduler.location_ping_retention_days = 0
        path = _seed_location(config, "alice")
        _seed_caches(config, {"old": _ago(5000), "empty": ""})

        run_cleanup_checks(config)

        assert _counts(path)["location_pings"] == 2
        assert _cached(config) == ({"old", "empty"}, {"old", "empty"})

    def test_a_failing_cache_prune_does_not_stop_the_points(self, config):
        path = _seed_location(config, "bob")
        with patch("istota.db.cleanup_old_geocodes",
                   side_effect=sqlite3.OperationalError("database is locked")):
            run_cleanup_checks(config)
        assert _counts(path) == AFTER_CLEANUP


class TestUserRemoveSaysSo:
    def _remove(self, config):
        from istota import user_profiles

        user_profiles.ensure_profile(config.db_path, "alice")
        return removal_archive.remove_user(config, "alice")

    def test_the_shared_addresses_are_named_as_kept(self, config):
        _seed_caches(config, {"somewhere": _ago(1)})
        report = self._remove(config)
        assert report.complete
        [line] = [line for line in report.kept if "looked-up addresses" in line]
        assert "30 days" in line
        assert _cached(config)[0] == {"somewhere"}

    def test_no_end_is_promised_when_the_retention_is_off(self, config):
        config.scheduler.location_ping_retention_days = 0
        _seed_caches(config, {"somewhere": _ago(1)})
        [line] = [line for line in self._remove(config).kept if "looked-up addresses" in line]
        assert "days" not in line.split("`location_ping_retention_days`")[0]

    def test_nothing_is_said_when_there_are_none(self, config):
        assert self._remove(config).kept == []

    def test_a_failed_look_at_the_caches_does_not_end_the_removal(self, config):
        with patch("istota.db.has_cached_geocodes",
                   side_effect=sqlite3.OperationalError("disk I/O error")):
            report = self._remove(config)
        assert report.complete
        assert any("not checked" in line for line in report.kept)
