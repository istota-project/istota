"""Removing a user takes their bell rows with them (#1099)."""

from istota import db, user_profiles
from istota.notifications import store


def test_removing_a_user_takes_their_bell_rows(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    user_profiles.ensure_profile(path, "alice")
    user_profiles.ensure_profile(path, "bob")
    with db.get_db(path) as conn:
        store.write_notification(
            conn, "alice", source="task_alert", dedup_key="undelivered:41",
            title="Could not deliver an answer", body="the previous person's whole answer",
        )
        store.write_notification(
            conn, "bob", source="task_alert", dedup_key="undelivered:42",
            title="Could not deliver an answer", body="bob's answer",
        )
    assert user_profiles.delete_profile(path, "alice") is True

    user_profiles.ensure_profile(path, "alice")  # a new person, same id
    with db.get_db(path) as conn:
        left = conn.execute("SELECT user_id FROM notifications").fetchall()
    assert [r["user_id"] for r in left] == ["bob"]
