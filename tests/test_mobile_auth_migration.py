"""Mobile handoffs upgrade the framework DB without changing push enrollment."""

import sqlite3

import pytest

from istota import db


def test_mobile_schema_upgrade_retains_push_rows(tmp_path):
    path = tmp_path / "upgrade.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        conn.execute("DROP TABLE IF EXISTS web_mobile_auth_requests")
        conn.execute("INSERT INTO push_devices(user_id,token,environment) VALUES('alice',?,'sandbox')", ("ab" * 32,))
    for _ in range(2):
        db.init_db(path)
    with db.get_db(path) as conn:
        assert conn.execute("SELECT count(*) FROM web_mobile_auth_requests").fetchone()[0] == 0
        assert tuple(conn.execute("SELECT user_id,token,environment FROM push_devices").fetchone()) == ("alice", "ab" * 32, "sandbox")
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(web_mobile_auth_requests)")}
        assert {"idx_web_mobile_auth_expiry", "idx_web_mobile_auth_code", "idx_web_mobile_auth_source"} <= indexes


def test_mobile_migration_joins_callers_transaction(db_path):
    with db.get_db(db_path) as conn:
        conn.execute("INSERT INTO push_state(user_id) VALUES('alice')")
        db._migrate_mobile_auth_requests(conn)
        conn.rollback()
        assert conn.execute("SELECT count(*) FROM push_state").fetchone()[0] == 0
        conn.execute("INSERT INTO web_mobile_auth_requests(request_id,challenge,state,source,created_at,expires_at,code_digest) VALUES('one','c','s','ip','now','later','digest')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO web_mobile_auth_requests(request_id,challenge,state,source,created_at,expires_at,code_digest) VALUES('two','c','s','ip','now','later','digest')")


PAIRING_INDEXES = {"idx_web_mobile_pairings_user", "idx_web_mobile_pairings_expiry"}


def _pairing_shape(conn):
    columns = [tuple(c) for c in conn.execute("PRAGMA table_info(web_mobile_pairings)").fetchall()]
    indexes = {}
    for row in conn.execute("PRAGMA index_list(web_mobile_pairings)").fetchall():
        indexes[row[1]] = (row[2], [r[2] for r in conn.execute(f"PRAGMA index_info({row[1]})").fetchall()])
    return columns, indexes


def test_pairing_table_reaches_an_old_database(tmp_path):
    path = tmp_path / "upgrade.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        conn.execute("DROP TABLE web_mobile_pairings")
        conn.execute("INSERT INTO push_devices(user_id,token,environment) VALUES('alice',?,'sandbox')", ("cd" * 32,))
    for _ in range(2):
        db.init_db(path)
    with db.get_db(path) as conn:
        assert conn.execute("SELECT count(*) FROM web_mobile_pairings").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM push_devices").fetchone()[0] == 1
        assert PAIRING_INDEXES <= set(_pairing_shape(conn)[1])


def test_pairing_migration_matches_schema_sql(tmp_path):
    from_schema = sqlite3.connect(tmp_path / "schema.db")
    migrated = sqlite3.connect(tmp_path / "migrated.db")
    try:
        from_schema.executescript(db._resolve_schema_path().read_text())
        db._migrate_mobile_pairings(migrated)
        db._migrate_mobile_pairings(migrated)
        assert _pairing_shape(migrated) == _pairing_shape(from_schema)
        assert PAIRING_INDEXES <= set(_pairing_shape(migrated)[1])
    finally:
        from_schema.close()
        migrated.close()


def test_pairing_migration_joins_callers_transaction(db_path):
    with db.get_db(db_path) as conn:
        conn.execute("INSERT INTO push_state(user_id) VALUES('alice')")
        db._migrate_mobile_pairings(conn)
        conn.rollback()
        assert conn.execute("SELECT count(*) FROM push_state").fetchone()[0] == 0
        insert = ("INSERT INTO web_mobile_pairings(code_digest,user_id,auth_method,auth_epoch,created_at,expires_at) "
                  "VALUES('digest',?,'email',0,'now','later')")
        conn.execute(insert, ("alice",))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("bob",))


@pytest.mark.parametrize("table", ["web_mobile_auth_requests", "web_mobile_pairings"])
def test_a_handoff_table_from_before_the_sign_in_time_gains_it(tmp_path, table):
    path = tmp_path / "upgrade.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        conn.execute(f"ALTER TABLE {table} DROP COLUMN session_started_at")
    db.init_db(path)
    with db.get_db(path) as conn:
        assert "session_started_at" in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
