"""Deleting a place that has history (ISSUE-1177).

``connect`` turns foreign keys on, and three columns besides
``location_pings.place_id`` reference ``places(id)``: ``visits.place_id``,
``location_state.current_place_id`` and ``location_state.last_ping_place_id``.
A delete that cleared only the pings failed for every place that had ever
been visited.

A deleted place keeps its visit history under its name: the visits lose
their ``place_id`` and keep ``place_name``. An open visit at the place is
closed at the last ping it holds, since nothing will close it afterwards,
and the state machine forgets the place.
"""

from __future__ import annotations

import pytest

from istota.location import db as location_db
from tests.test_location import _run_cli, _skill


def _seed_visited(db_path):
    """A place with one closed visit and three pings attached to it."""
    location_db.init_db(db_path)
    with location_db.connect(db_path) as conn:
        pid = location_db.add_place(conn, "cafe", 34.0, -118.0, radius_meters=100)
        vid = location_db.open_visit(conn, pid, "cafe", "2026-05-08T10:00:00Z")
        for ts in ("2026-05-08T10:00:00Z", "2026-05-08T10:30:00Z",
                   "2026-05-08T11:00:00Z"):
            ping_id = location_db.insert_ping(
                conn, ts, 34.0, -118.0, accuracy=5.0, place_id=pid,
            )
            location_db.update_ping_place(conn, ping_id, pid, vid)
        location_db.close_visit(conn, vid, "2026-05-08T11:00:00Z")
        conn.commit()
    return pid, vid


def _seed_open_visit(db_path):
    """The user is at the place now: an open visit the state machine holds."""
    location_db.init_db(db_path)
    with location_db.connect(db_path) as conn:
        pid = location_db.add_place(conn, "cafe", 34.0, -118.0, radius_meters=100)
        vid = location_db.open_visit(conn, pid, "cafe", "2026-05-08T10:00:00Z")
        for ts in ("2026-05-08T10:00:00Z", "2026-05-08T10:05:00Z",
                   "2026-05-08T10:10:00Z"):
            ping_id = location_db.insert_ping(
                conn, ts, 34.0, -118.0, accuracy=5.0, place_id=pid,
            )
            location_db.update_ping_place(conn, ping_id, pid, vid)
        # Walking away: the exit timer links these to the open visit too.
        for ts in ("2026-05-08T10:12:00Z", "2026-05-08T10:14:00Z"):
            ping_id = location_db.insert_ping(
                conn, ts, 34.01, -118.0, accuracy=5.0,
            )
            location_db.update_ping_place(conn, ping_id, None, vid)
        location_db.set_location_state(
            conn, current_place_id=pid, current_visit_id=vid,
            consecutive_count=2, last_ping_place_id=None,
            exit_started_at="2026-05-08T10:12:00Z",
        )
        conn.commit()
    return pid, vid


def _visit(db_path, vid):
    with location_db.connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM visits WHERE id = ?", (vid,),
        ).fetchone()
        return dict(row) if row else None


class TestDeleteHelper:
    def test_a_visited_place_is_deleted_and_its_visit_kept_by_name(self, tmp_path):
        db_path = tmp_path / "location.db"
        pid, vid = _seed_visited(db_path)

        with location_db.connect(db_path) as conn:
            assert location_db.delete_place_by_id(conn, pid) is True
            conn.commit()

        with location_db.connect(db_path) as conn:
            assert location_db.get_place_by_id(conn, pid) is None
            pings = conn.execute(
                "SELECT place_id, visit_id FROM location_pings",
            ).fetchall()
        visit = _visit(db_path, vid)
        assert visit["place_id"] is None
        assert visit["place_name"] == "cafe"
        assert visit["exited_at"] == "2026-05-08T11:00:00Z"
        assert [(p["place_id"], p["visit_id"]) for p in pings] == [(None, vid)] * 3

    def test_the_place_the_user_is_at_now_can_be_deleted(self, tmp_path):
        db_path = tmp_path / "location.db"
        pid, vid = _seed_open_visit(db_path)

        with location_db.connect(db_path) as conn:
            assert location_db.delete_place_by_id(conn, pid) is True
            conn.commit()
            state = location_db.get_location_state(conn)
            assert location_db.get_open_visit(conn) is None

        assert state.current_place_id is None
        assert state.current_visit_id is None
        assert state.exit_started_at is None
        # Hysteresis toward somewhere else is not this place's to reset.
        assert state.last_ping_place_id is None
        assert state.consecutive_count == 2

        visit = _visit(db_path, vid)
        assert visit["place_id"] is None
        assert visit["place_name"] == "cafe"
        # Closed where the user was last seen inside the place: not at the
        # delete, and not at the away pings the exit timer linked to it.
        assert visit["exited_at"] == "2026-05-08T10:10:00Z"
        assert visit["duration_sec"] == 600

    def test_state_at_another_place_is_left_alone(self, tmp_path):
        db_path = tmp_path / "location.db"
        location_db.init_db(db_path)
        with location_db.connect(db_path) as conn:
            home = location_db.add_place(conn, "home", 34.0, -118.0)
            gym = location_db.add_place(conn, "gym", 34.1, -118.1)
            home_visit = location_db.open_visit(
                conn, home, "home", "2026-05-08T10:00:00Z",
            )
            # At home, the last ping was inside the gym's geofence.
            location_db.set_location_state(
                conn, current_place_id=home, current_visit_id=home_visit,
                consecutive_count=1, last_ping_place_id=gym,
                exit_started_at="2026-05-08T10:20:00Z",
            )
            conn.commit()

            assert location_db.delete_place_by_id(conn, gym) is True
            conn.commit()
            state = location_db.get_location_state(conn)
            open_visit = location_db.get_open_visit(conn)

        assert state.current_place_id == home
        assert state.current_visit_id == home_visit
        assert state.exit_started_at == "2026-05-08T10:20:00Z"
        assert state.last_ping_place_id is None
        assert state.consecutive_count == 0
        assert open_visit.id == home_visit

    def test_an_unknown_id_deletes_nothing(self, tmp_path):
        db_path = tmp_path / "location.db"
        pid, _vid = _seed_visited(db_path)
        with location_db.connect(db_path) as conn:
            assert location_db.delete_place_by_id(conn, pid + 100) is False
            assert location_db.get_place_by_id(conn, pid) is not None

    def test_reconcile_keeps_a_deleted_place_s_visit(self, tmp_path):
        """The reconciler cannot re-derive a visit whose pings lost their
        place, so it must not delete one either."""
        db_path = tmp_path / "location.db"
        pid, vid = _seed_visited(db_path)
        with location_db.connect(db_path) as conn:
            location_db.delete_place_by_id(conn, pid)
            conn.commit()
            location_db.reconcile_visits(
                conn, "2026-05-08T00:00:00Z", "2026-05-09T00:00:00Z",
                grace_minutes=10.0, min_pings=3, min_dwell_sec=60,
            )
            conn.commit()

        visit = _visit(db_path, vid)
        assert visit is not None
        assert visit["place_name"] == "cafe"

    def test_a_place_saved_over_the_deleted_one_takes_its_visit_once(
        self, tmp_path,
    ):
        """The new place adopts the old pings; reconcile then rebuilds the
        visit under the new name and the unlinked copy goes, rather than two
        rows covering one stay."""
        from istota.location.logic import assign_pings_to_place

        db_path = tmp_path / "location.db"
        pid, _vid = _seed_visited(db_path)
        with location_db.connect(db_path) as conn:
            location_db.delete_place_by_id(conn, pid)
            new_pid = location_db.add_place(conn, "new cafe", 34.0, -118.0)
            assign_pings_to_place(conn, new_pid, 34.0, -118.0, 100)
            location_db.reconcile_visits(
                conn, "2026-05-08T09:00:00Z", "2026-05-08T15:00:00Z",
                grace_minutes=10.0, min_pings=3, min_dwell_sec=60,
            )
            conn.commit()
            visits = location_db.get_visits(conn)

        assert [(v.place_id, v.place_name, v.entered_at, v.exited_at)
                for v in visits] == [
            (new_pid, "new cafe", "2026-05-08T10:00:00Z", "2026-05-08T11:00:00Z"),
        ]


class TestBothSurfaces:
    def test_the_skill_deletes_a_visited_place(self, tmp_path):
        db_path = tmp_path / "location.db"
        pid, vid = _seed_visited(db_path)

        output = _run_cli(_skill().cmd_delete, db_path, name="cafe", id=None)

        assert output == {"status": "ok", "deleted": "cafe"}
        with location_db.connect(db_path) as conn:
            assert location_db.get_place_by_id(conn, pid) is None
        assert _visit(db_path, vid)["place_name"] == "cafe"

    def test_the_web_helper_deletes_a_visited_place(self, tmp_path):
        pytest.importorskip("fastapi")
        from istota.webui.app import _location_delete_place

        db_path = tmp_path / "location.db"
        pid, vid = _seed_open_visit(db_path)

        assert _location_delete_place(str(db_path), pid) is True
        with location_db.connect(db_path) as conn:
            assert location_db.get_place_by_id(conn, pid) is None
        assert _visit(db_path, vid)["place_id"] is None
