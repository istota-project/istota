"""Tests for the temporal knowledge graph module."""

import sqlite3
from datetime import date, timedelta

import pytest

from istota.memory.knowledge_graph import (
    AUTO_EXPIRE_PREDICATES,
    DEFAULT_EPHEMERAL_TTL_DAYS,
    EPHEMERAL_PREDICATES,
    FUZZY_DEDUP_THRESHOLD,
    KnowledgeFact,
    SINGLE_VALUED_PREDICATES,
    TEMPORARY_PREDICATES,
    _normalize,
    _fact_similarity,
    _tokenize,
    add_fact,
    cleanup_old_audit_rows,
    delete_fact,
    ensure_table,
    find_duplicate,
    format_facts_for_prompt,
    get_current_facts,
    get_entity_timeline,
    get_fact,
    get_fact_count,
    get_facts_as_of,
    get_fact_history,
    invalidate_fact,
    invalidation_refusal,
    select_relevant_facts,
)


@pytest.fixture
def conn(tmp_path):
    """Create a test database with knowledge_facts table."""
    db_path = tmp_path / "test.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    ensure_table(conn)
    return conn


class TestEnsureTable:
    def test_creates_table(self, conn):
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )]
        assert "knowledge_facts" in tables

    def test_idempotent(self, conn):
        """Calling ensure_table twice doesn't error."""
        ensure_table(conn)
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )]
        assert "knowledge_facts" in tables

    def test_indexes_created(self, conn):
        indexes = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='knowledge_facts'"
        )]
        assert "idx_kf_user_subject" in indexes
        assert "idx_kf_user_predicate" in indexes
        assert "idx_kf_current" in indexes
        assert "idx_kf_unique_current" in indexes

    def test_unique_index_blocks_duplicate_current_facts(self, conn):
        """Raw INSERT of duplicate current triple is blocked by unique index."""
        conn.execute(
            "INSERT INTO knowledge_facts (user_id, subject, predicate, object) "
            "VALUES (?, ?, ?, ?)",
            ("user1", "bob", "knows", "python"),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO knowledge_facts (user_id, subject, predicate, object) "
                "VALUES (?, ?, ?, ?)",
                ("user1", "bob", "knows", "python"),
            )

    def test_unique_index_allows_historical_duplicates(self, conn):
        """Same triple can appear multiple times in historical record."""
        conn.execute(
            "INSERT INTO knowledge_facts (user_id, subject, predicate, object, valid_until) "
            "VALUES (?, ?, ?, ?, ?)",
            ("user1", "bob", "knows", "python", "2026-01-01"),
        )
        conn.execute(
            "INSERT INTO knowledge_facts (user_id, subject, predicate, object, valid_until) "
            "VALUES (?, ?, ?, ?, ?)",
            ("user1", "bob", "knows", "python", "2026-02-01"),
        )
        # One current, two historical — no error
        conn.execute(
            "INSERT INTO knowledge_facts (user_id, subject, predicate, object) "
            "VALUES (?, ?, ?, ?)",
            ("user1", "bob", "knows", "python"),
        )

    def test_ensure_table_survives_existing_duplicates(self, tmp_path, caplog):
        """If current-fact duplicates exist, ensure_table logs warning but does not crash."""
        import logging
        db_path = tmp_path / "dup.db"
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        # Create table without unique index, insert dupes
        conn.execute("""
            CREATE TABLE knowledge_facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                object TEXT NOT NULL,
                valid_from TEXT,
                valid_until TEXT,
                temporary INTEGER DEFAULT 0,
                confidence REAL DEFAULT 1.0,
                source_task_id INTEGER,
                source_type TEXT DEFAULT 'extracted',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        for _ in range(2):
            conn.execute(
                "INSERT INTO knowledge_facts (user_id, subject, predicate, object) "
                "VALUES (?, ?, ?, ?)",
                ("user1", "bob", "knows", "python"),
            )
        with caplog.at_level(logging.WARNING, logger="istota.knowledge_graph"):
            ensure_table(conn)
        assert any("duplicate" in r.message.lower() for r in caplog.records)


class _ConnProxy:
    """Wraps a sqlite3 connection so a test can intercept execute() calls."""

    def __init__(self, real, on_execute=None):
        self._real = real
        self._on_execute = on_execute

    def execute(self, sql, params=()):
        if self._on_execute is not None:
            self._on_execute(sql, params, self._real)
        return self._real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._real, name)


class TestAddFactRaceCondition:
    def test_add_fact_returns_none_on_constraint_race(self, conn):
        """If the SELECT dedup passes but the INSERT hits the unique constraint
        (because another writer inserted the same triple in between),
        add_fact must return None rather than raising IntegrityError.
        """
        import istota.memory.knowledge_graph as kg

        inserted = {"done": False}

        def interceptor(sql, params, real):
            if (
                not inserted["done"]
                and sql.strip().upper().startswith("INSERT OR IGNORE INTO KNOWLEDGE_FACTS")
            ):
                real.execute(
                    "INSERT INTO knowledge_facts "
                    "(user_id, subject, predicate, object) VALUES (?, ?, ?, ?)",
                    ("user1", "bob", "likes", "coffee"),
                )
                inserted["done"] = True

        proxy = _ConnProxy(conn, on_execute=interceptor)
        result = kg.add_fact(proxy, "user1", "bob", "likes", "coffee")
        assert result is None
        count = conn.execute(
            "SELECT COUNT(*) FROM knowledge_facts WHERE subject='bob' "
            "AND predicate='likes' AND object='coffee'"
        ).fetchone()[0]
        assert count == 1

    def test_add_fact_still_dedups_via_select_path(self, conn):
        """Normal dedup (no race) still returns None via the SELECT check,
        without relying on the constraint.
        """
        id1 = add_fact(conn, "user1", "bob", "enjoys", "hiking")
        id2 = add_fact(conn, "user1", "bob", "enjoys", "hiking")
        assert id1 is not None
        assert id2 is None


class TestAddFact:
    def test_basic_insert(self, conn):
        fact_id = add_fact(conn, "user1", "Bob", "works_at", "Acme")
        assert fact_id is not None
        fact = get_fact(conn, fact_id)
        assert fact.subject == "bob"
        assert fact.predicate == "works_at"
        assert fact.object == "acme"
        assert fact.user_id == "user1"
        assert fact.valid_until is None
        assert fact.temporary is False

    def test_normalizes_input(self, conn):
        fact_id = add_fact(conn, "user1", "  Bob  ", "Works_At", "  Acme Corp  ")
        fact = get_fact(conn, fact_id)
        assert fact.subject == "bob"
        assert fact.predicate == "works_at"
        assert fact.object == "acme corp"

    def test_duplicate_detection(self, conn):
        id1 = add_fact(conn, "user1", "bob", "knows", "python")
        id2 = add_fact(conn, "user1", "bob", "knows", "python")
        assert id1 is not None
        assert id2 is None  # Duplicate

    def test_duplicate_only_checks_current(self, conn):
        """A fact that has been invalidated can be re-added."""
        id1 = add_fact(conn, "user1", "bob", "knows", "python")
        invalidate_fact(conn, "user1", id1, ended="2026-01-01")
        id2 = add_fact(conn, "user1", "bob", "knows", "python")
        assert id2 is not None
        assert id2 != id1

    def test_different_users_not_duplicate(self, conn):
        id1 = add_fact(conn, "user1", "bob", "knows", "python")
        id2 = add_fact(conn, "user2", "bob", "knows", "python")
        assert id1 is not None
        assert id2 is not None

    def test_with_valid_from(self, conn):
        fact_id = add_fact(conn, "user1", "bob", "works_at", "acme",
                           valid_from="2025-06-01")
        fact = get_fact(conn, fact_id)
        assert fact.valid_from == "2025-06-01"

    def test_with_source_tracking(self, conn):
        fact_id = add_fact(conn, "user1", "bob", "works_at", "acme",
                           source_task_id=123, source_type="user_stated")
        fact = get_fact(conn, fact_id)
        assert fact.source_task_id == 123
        assert fact.source_type == "user_stated"

    def test_with_confidence(self, conn):
        fact_id = add_fact(conn, "user1", "bob", "knows", "rust", confidence=0.7)
        fact = get_fact(conn, fact_id)
        assert fact.confidence == 0.7


class TestSupersession:
    def test_single_valued_supersedes(self, conn):
        """New value for single-valued predicate supersedes old one."""
        id1 = add_fact(conn, "user1", "bob", "works_at", "acme",
                       valid_from="2025-01-01")
        id2 = add_fact(conn, "user1", "bob", "works_at", "globex",
                       valid_from="2026-04-01")

        old = get_fact(conn, id1)
        new = get_fact(conn, id2)
        assert old.valid_until == "2026-04-01"  # Superseded
        assert new.valid_until is None  # Current

    def test_single_valued_supersession_uses_today_when_no_valid_from(self, conn):
        """When new fact has no valid_from, supersession date is today."""
        from datetime import date as date_cls
        id1 = add_fact(conn, "user1", "bob", "lives_in", "brooklyn")
        add_fact(conn, "user1", "bob", "lives_in", "manhattan")

        old = get_fact(conn, id1)
        assert old.valid_until == date_cls.today().isoformat()

    def test_multi_valued_no_supersession(self, conn):
        """Multi-valued predicates allow concurrent facts."""
        id1 = add_fact(conn, "user1", "bob", "knows", "python")
        id2 = add_fact(conn, "user1", "bob", "knows", "go")

        fact1 = get_fact(conn, id1)
        fact2 = get_fact(conn, id2)
        assert fact1.valid_until is None  # Both current
        assert fact2.valid_until is None

    def test_all_single_valued_predicates_supersede(self, conn):
        """Every predicate in SINGLE_VALUED_PREDICATES triggers supersession."""
        for pred in SINGLE_VALUED_PREDICATES:
            id1 = add_fact(conn, "user1", "test", pred, "old_value")
            add_fact(conn, "user1", "test", pred, "new_value")
            old = get_fact(conn, id1)
            assert old.valid_until is not None, f"{pred} should supersede"

    @pytest.mark.parametrize("pred,old,new", [
        ("has_role", "engineer", "senior engineer"),
        ("lives_in", "new york", "york"),
        ("works_at", "acme", "acme labs"),
        ("has_role", "senior staff software engineer", "principal staff software engineer"),
    ])
    def test_a_changed_single_value_supersedes(self, conn, pred, old, new):
        """ISSUE-1195: a single value that adds or drops a word replaces the old one."""
        id1 = add_fact(conn, "alice", "alice", pred, old, valid_from="2025-01-01")
        id2 = add_fact(conn, "alice", "alice", pred, new, valid_from="2026-11-01")
        assert id2 is not None
        current = [f.object for f in get_current_facts(conn, "alice", predicate=pred)]
        assert current == [new]
        assert get_fact(conn, id1).valid_until == "2026-11-01"

    def test_a_single_value_differing_only_in_spacing_is_the_same(self, conn):
        id1 = add_fact(conn, "alice", "alice", "works_at", "acme corp",
                       valid_from="2025-01-01")
        assert add_fact(conn, "alice", "alice", "works_at", "  Acme   Corp ",
                        valid_from="2026-11-01") is None
        assert get_fact(conn, id1).valid_until is None

    def test_a_stored_value_with_inner_spacing_still_matches(self, conn):
        """Rows written before `_normalize` collapsed whitespace are not superseded by a respacing."""
        conn.execute(
            "INSERT INTO knowledge_facts (user_id, subject, predicate, object) "
            "VALUES ('alice', 'alice', 'works_at', 'acme  corp')"
        )
        assert add_fact(conn, "alice", "alice", "works_at", "acme corp") is None
        current = get_current_facts(conn, "alice", predicate="works_at")
        assert [(f.object, f.valid_until) for f in current] == [("acme  corp", None)]

    def test_an_ended_single_value_with_a_shared_word_is_kept(self, conn):
        """A past value is history, not a near-duplicate of the current one."""
        # No start: the current row counts as current through the past period.
        add_fact(conn, "alice", "alice", "has_role", "senior engineer")
        old_id = add_fact(conn, "alice", "alice", "has_role", "engineer",
                          valid_from="2020-01-01", valid_until="2024-12-31")
        assert old_id is not None
        current = [f.object for f in get_current_facts(conn, "alice", predicate="has_role")]
        assert current == ["senior engineer"]

    def test_supersession_scoped_to_user(self, conn):
        """Supersession only affects same user's facts."""
        id1 = add_fact(conn, "user1", "bob", "works_at", "acme")
        add_fact(conn, "user2", "bob", "works_at", "globex")

        fact1 = get_fact(conn, id1)
        assert fact1.valid_until is None  # User1's fact untouched


class TestTemporaryFacts:
    def test_temporary_flag_set(self, conn):
        fact_id = add_fact(conn, "user1", "bob", "works_at", "acme", temporary=True)
        fact = get_fact(conn, fact_id)
        assert fact.temporary is True

    def test_temporary_predicate_auto_flags(self, conn):
        """Predicates in TEMPORARY_PREDICATES are auto-flagged as temporary."""
        fact_id = add_fact(conn, "user1", "bob", "staying_in", "lisbon")
        fact = get_fact(conn, fact_id)
        assert fact.temporary is True

    def test_temporary_does_not_supersede_permanent(self, conn):
        """Temporary facts coexist with permanent facts."""
        id_perm = add_fact(conn, "user1", "bob", "lives_in", "brooklyn")
        id_temp = add_fact(conn, "user1", "bob", "lives_in", "lisbon",
                           temporary=True, valid_until="2026-07-01")

        perm = get_fact(conn, id_perm)
        temp = get_fact(conn, id_temp)
        assert perm.valid_until is None  # Permanent still current
        assert temp.valid_until == "2026-07-01"
        assert temp.temporary is True

    def test_permanent_supersedes_even_with_temporary_present(self, conn):
        """A new permanent fact supersedes old permanent, ignoring temporaries."""
        id_old = add_fact(conn, "user1", "bob", "lives_in", "brooklyn")
        add_fact(conn, "user1", "bob", "staying_in", "lisbon",
                 temporary=True, valid_until="2026-07-01")
        id_new = add_fact(conn, "user1", "bob", "lives_in", "manhattan",
                          valid_from="2026-08-01")

        old = get_fact(conn, id_old)
        new = get_fact(conn, id_new)
        assert old.valid_until == "2026-08-01"  # Superseded
        assert new.valid_until is None  # Current


class TestEphemeralPredicateSets:
    """The two-lever sets must stay consistent: everything that auto-expires is
    ephemeral, and `decided` is ephemeral (demoted) but never auto-expired."""

    def test_auto_expire_is_subset_of_ephemeral(self):
        assert AUTO_EXPIRE_PREDICATES <= EPHEMERAL_PREDICATES

    def test_decided_demoted_but_not_auto_expired(self):
        assert "decided" in EPHEMERAL_PREDICATES
        assert "decided" not in AUTO_EXPIRE_PREDICATES


class TestEphemeralAutoExpiry:
    """ISSUE-109 lever 1: point-in-time ephemeral facts get a default
    valid_until so they age out of the always-current view automatically."""

    def _expected_expiry(self, base: str) -> str:
        return (date.fromisoformat(base) + timedelta(days=DEFAULT_EPHEMERAL_TTL_DAYS)).isoformat()

    def test_interested_in_gets_default_valid_until(self, conn):
        fact_id = add_fact(conn, "user1", "bob", "interested_in", "orion eco")
        fact = get_fact(conn, fact_id)
        assert fact.valid_until == self._expected_expiry(date.today().isoformat())

    def test_completed_default_expiry_anchored_on_valid_from(self, conn):
        """When valid_from (the event date) is given, the TTL counts from it,
        not from today — a project completed long ago is already historical."""
        fact_id = add_fact(
            conn, "user1", "bob", "completed", "project-x",
            valid_from="2026-01-01",
        )
        fact = get_fact(conn, fact_id)
        assert fact.valid_until == self._expected_expiry("2026-01-01")

    def test_acquired_and_disposed_and_traveled_all_expire(self, conn):
        for pred, obj in [
            ("acquired", "arc desk lamp"),
            ("disposed_of", "clamp lamp"),
            ("traveled_to", "lisbon"),
        ]:
            fid = add_fact(conn, "user1", "bob", pred, obj)
            assert get_fact(conn, fid).valid_until is not None, pred

    def test_explicit_valid_until_wins(self, conn):
        """A caller/extractor-supplied valid_until is never overridden."""
        fact_id = add_fact(
            conn, "user1", "bob", "interested_in", "vega piston",
            valid_until="2026-06-05",
        )
        fact = get_fact(conn, fact_id)
        assert fact.valid_until == "2026-06-05"

    def test_decided_not_auto_expired(self, conn):
        """`decided` is excluded — durable decisions legitimately persist;
        the extractor sets valid_until case-by-case for short-lived ones."""
        fact_id = add_fact(conn, "user1", "bob", "decided", "go remote-first")
        fact = get_fact(conn, fact_id)
        assert fact.valid_until is None

    def test_durable_predicate_not_auto_expired(self, conn):
        fact_id = add_fact(conn, "user1", "bob", "works_at", "acme")
        assert get_fact(conn, fact_id).valid_until is None

    def test_temporary_ephemeral_not_auto_expired(self, conn):
        """Temporary facts have their own lifecycle — skip the default."""
        fact_id = add_fact(
            conn, "user1", "bob", "acquired", "rental car",
            temporary=True,
        )
        assert get_fact(conn, fact_id).valid_until is None

    def test_old_ephemeral_fact_excluded_from_current(self, conn):
        """An ephemeral fact whose anchored window has closed is not current."""
        add_fact(
            conn, "user1", "bob", "completed", "ancient project",
            valid_from="2020-01-01",
        )
        current = get_current_facts(conn, "user1")
        assert all(f.object != "ancient project" for f in current)


class TestInvalidateFact:
    def test_invalidate(self, conn):
        fact_id = add_fact(conn, "user1", "bob", "knows", "python")
        result = invalidate_fact(conn, "user1", fact_id, ended="2026-04-08")
        assert result is True
        fact = get_fact(conn, fact_id)
        assert fact.valid_until == "2026-04-08"

    def test_invalidate_defaults_to_today(self, conn):
        from datetime import date as date_cls
        fact_id = add_fact(conn, "user1", "bob", "knows", "python")
        invalidate_fact(conn, "user1", fact_id)
        fact = get_fact(conn, fact_id)
        assert fact.valid_until == date_cls.today().isoformat()

    def test_invalidate_already_invalidated(self, conn):
        fact_id = add_fact(conn, "user1", "bob", "knows", "python")
        invalidate_fact(conn, "user1", fact_id, ended="2026-01-01")
        result = invalidate_fact(conn, "user1", fact_id, ended="2026-04-08")
        assert result is False  # Already had valid_until

    def test_invalidate_nonexistent(self, conn):
        result = invalidate_fact(conn, "user1", 9999)
        assert result is False


class TestDeleteFact:
    def test_delete(self, conn):
        fact_id = add_fact(conn, "user1", "bob", "knows", "python")
        result = delete_fact(conn, "user1", fact_id)
        assert result is True
        assert get_fact(conn, fact_id) is None

    def test_delete_nonexistent(self, conn):
        result = delete_fact(conn, "user1", 9999)
        assert result is False


class TestFactMutationsAreScopedToTheCaller:
    """ISSUE-875: ending or deleting a fact matches the caller's user too."""

    def test_invalidate_another_users_fact_is_refused(self, conn):
        fact_id = add_fact(conn, "alice", "alice", "lives_in", "lisbon")
        assert invalidate_fact(conn, "bob", fact_id, ended="2026-04-08") is False
        assert get_fact(conn, fact_id).valid_until is None
        assert [r.op for r in get_fact_history(conn, "alice")] == ["insert"]

    def test_delete_another_users_fact_is_refused(self, conn):
        fact_id = add_fact(conn, "alice", "alice", "lives_in", "lisbon")
        assert delete_fact(conn, "bob", fact_id) is False
        assert get_fact(conn, fact_id) is not None
        assert [r.op for r in get_fact_history(conn, "alice")] == ["insert"]

    def test_own_fact_audit_rows_carry_the_task(self, conn):
        ended_id = add_fact(conn, "bob", "bob", "lives_in", "lisbon")
        deleted_id = add_fact(conn, "bob", "bob", "knows", "python")
        assert invalidate_fact(
            conn, "bob", ended_id, ended="2026-04-08", source_task_id=77,
        ) is True
        assert delete_fact(conn, "bob", deleted_id, source_task_id=78) is True
        rows = {r.op: r for r in get_fact_history(conn, "bob")}
        assert (rows["invalidate"].fact_id, rows["invalidate"].source_task_id) == (ended_id, 77)
        assert (rows["delete"].fact_id, rows["delete"].source_task_id) == (deleted_id, 78)


class TestGetCurrentFacts:
    def test_returns_only_current(self, conn):
        add_fact(conn, "user1", "bob", "works_at", "acme")
        add_fact(conn, "user1", "bob", "works_at", "globex",
                 valid_from="2026-04-01")

        facts = get_current_facts(conn, "user1")
        assert len(facts) == 1
        assert facts[0].object == "globex"

    def test_filter_by_subject(self, conn):
        add_fact(conn, "user1", "bob", "knows", "python")
        add_fact(conn, "user1", "istota", "uses_tech", "svelte")

        facts = get_current_facts(conn, "user1", subject="bob")
        assert len(facts) == 1
        assert facts[0].subject == "bob"

    def test_filter_by_predicate(self, conn):
        add_fact(conn, "user1", "bob", "knows", "python")
        add_fact(conn, "user1", "bob", "works_at", "acme")

        facts = get_current_facts(conn, "user1", predicate="knows")
        assert len(facts) == 1
        assert facts[0].predicate == "knows"

    def test_empty_result(self, conn):
        facts = get_current_facts(conn, "user1")
        assert facts == []

    def test_scoped_to_user(self, conn):
        add_fact(conn, "user1", "bob", "knows", "python")
        add_fact(conn, "user2", "alice", "knows", "go")

        facts = get_current_facts(conn, "user1")
        assert len(facts) == 1
        assert facts[0].subject == "bob"


class TestGetFactsAsOf:
    def test_historical_query(self, conn):
        add_fact(conn, "user1", "bob", "works_at", "acme",
                       valid_from="2025-01-01")
        add_fact(conn, "user1", "bob", "works_at", "globex",
                 valid_from="2026-04-01")

        # Query when at Acme
        facts = get_facts_as_of(conn, "user1", "2025-06-15")
        assert len(facts) == 1
        assert facts[0].object == "acme"

    def test_current_date_query(self, conn):
        add_fact(conn, "user1", "bob", "works_at", "acme",
                 valid_from="2025-01-01")
        add_fact(conn, "user1", "bob", "works_at", "globex",
                 valid_from="2026-04-01")

        facts = get_facts_as_of(conn, "user1", "2026-06-01")
        assert len(facts) == 1
        assert facts[0].object == "globex"

    def test_before_any_facts(self, conn):
        add_fact(conn, "user1", "bob", "works_at", "acme",
                 valid_from="2025-01-01")

        facts = get_facts_as_of(conn, "user1", "2024-01-01")
        assert len(facts) == 0

    def test_null_valid_from_always_matches(self, conn):
        """Facts with no valid_from are considered always valid from the start."""
        add_fact(conn, "user1", "bob", "knows", "python")  # No valid_from

        facts = get_facts_as_of(conn, "user1", "2020-01-01")
        assert len(facts) == 1

    def test_filter_by_subject(self, conn):
        add_fact(conn, "user1", "bob", "knows", "python")
        add_fact(conn, "user1", "istota", "uses_tech", "svelte")

        facts = get_facts_as_of(conn, "user1", "2026-06-01", subject="bob")
        assert len(facts) == 1
        assert facts[0].subject == "bob"


class TestGetEntityTimeline:
    def test_chronological_order(self, conn):
        add_fact(conn, "user1", "bob", "works_at", "acme",
                 valid_from="2025-01-01")
        add_fact(conn, "user1", "bob", "works_at", "globex",
                 valid_from="2026-04-01")
        add_fact(conn, "user1", "bob", "knows", "python",
                 valid_from="2020-01-01")

        timeline = get_entity_timeline(conn, "user1", "bob")
        assert len(timeline) == 3
        # Ordered by valid_from (or created_at if null)
        assert timeline[0].object == "python"
        assert timeline[1].object == "acme"
        assert timeline[2].object == "globex"

    def test_includes_historical_facts(self, conn):
        id1 = add_fact(conn, "user1", "bob", "works_at", "acme",
                       valid_from="2025-01-01")
        invalidate_fact(conn, "user1", id1, ended="2026-01-01")
        add_fact(conn, "user1", "bob", "works_at", "globex",
                 valid_from="2026-01-01")

        timeline = get_entity_timeline(conn, "user1", "bob")
        assert len(timeline) == 2

    def test_empty_timeline(self, conn):
        timeline = get_entity_timeline(conn, "user1", "nobody")
        assert timeline == []

    def test_normalizes_subject(self, conn):
        add_fact(conn, "user1", "Bob", "knows", "python")
        timeline = get_entity_timeline(conn, "user1", "  bob  ")
        assert len(timeline) == 1


class TestGetFact:
    def test_returns_fact(self, conn):
        fact_id = add_fact(conn, "user1", "bob", "knows", "python")
        fact = get_fact(conn, fact_id)
        assert fact is not None
        assert fact.id == fact_id

    def test_returns_none_for_nonexistent(self, conn):
        assert get_fact(conn, 9999) is None


class TestGetFactCount:
    def test_counts(self, conn):
        add_fact(conn, "user1", "bob", "works_at", "acme",
                 valid_from="2025-01-01")
        add_fact(conn, "user1", "bob", "works_at", "globex",
                 valid_from="2026-04-01")
        add_fact(conn, "user1", "bob", "knows", "python")

        counts = get_fact_count(conn, "user1")
        assert counts["total"] == 3
        assert counts["current"] == 2  # globex + python
        assert counts["superseded"] == 1  # acme, replaced by globex
        assert counts["expired"] == 0

    def test_empty(self, conn):
        counts = get_fact_count(conn, "user1")
        assert counts == {
            "total": 0, "current": 0, "expired": 0, "superseded": 0,
        }

    def test_a_future_expiry_is_current_not_historical(self, conn):
        """ISSUE-472: having a `valid_until` at all was read as expired.

        One durable fact, one expiring in the future, one already lapsed.
        The middle row is the regression: `get_current_facts` has always
        counted it as current, and the counter reported it as historical.
        """
        future = (date.today() + timedelta(days=30)).isoformat()
        past = (date.today() - timedelta(days=30)).isoformat()
        add_fact(conn, "user1", "bob", "knows", "python")
        add_fact(conn, "user1", "bob", "interested_in", "sailing",
                 valid_until=future)
        add_fact(conn, "user1", "bob", "traveled_to", "lisbon",
                 valid_until=past)

        counts = get_fact_count(conn, "user1")
        assert counts["total"] == 3
        assert counts["current"] == 2  # python + sailing
        assert counts["expired"] == 1  # lisbon
        assert counts["superseded"] == 0

    def test_current_agrees_with_get_current_facts(self, conn):
        """The two definitions of "current" in this module must not drift."""
        future = (date.today() + timedelta(days=30)).isoformat()
        add_fact(conn, "user1", "bob", "knows", "python")
        add_fact(conn, "user1", "bob", "interested_in", "sailing",
                 valid_until=future)
        add_fact(conn, "user1", "bob", "traveled_to", "lisbon",
                 valid_until=(date.today() - timedelta(days=1)).isoformat())

        counts = get_fact_count(conn, "user1")
        assert counts["current"] == len(get_current_facts(conn, "user1"))

    def test_expiring_today_is_not_current(self, conn):
        """`get_current_facts` uses a strict `>`, so today's expiry has passed."""
        today = date.today().isoformat()
        add_fact(conn, "user1", "bob", "interested_in", "sailing",
                 valid_until=today)

        counts = get_fact_count(conn, "user1")
        assert counts["current"] == 0
        assert counts["expired"] == 1
        assert counts["current"] == len(get_current_facts(conn, "user1"))

    def test_a_lapsed_temporary_fact_is_expired_not_superseded(self, conn):
        """Supersession skips temporary facts, so a lapsed one only expired."""
        add_fact(conn, "user1", "bob", "staying_in", "lisbon",
                 valid_until=(date.today() - timedelta(days=1)).isoformat())
        add_fact(conn, "user1", "bob", "staying_in", "porto")

        counts = get_fact_count(conn, "user1")
        assert counts["expired"] == 1
        assert counts["superseded"] == 0

    def test_a_lapsed_multi_valued_fact_is_expired_not_superseded(self, conn):
        """A live sibling under a multi-valued predicate replaced nothing."""
        add_fact(conn, "user1", "bob", "traveled_to", "lisbon",
                 valid_until=(date.today() - timedelta(days=1)).isoformat())
        add_fact(conn, "user1", "bob", "traveled_to", "porto")

        counts = get_fact_count(conn, "user1")
        assert counts["expired"] == 1
        assert counts["superseded"] == 0

    def test_the_buckets_partition_the_table(self, conn):
        add_fact(conn, "user1", "bob", "works_at", "acme",
                 valid_from="2025-01-01")
        add_fact(conn, "user1", "bob", "works_at", "globex",
                 valid_from="2026-04-01")
        add_fact(conn, "user1", "bob", "knows", "python")
        add_fact(conn, "user1", "bob", "interested_in", "sailing",
                 valid_until=(date.today() + timedelta(days=30)).isoformat())
        add_fact(conn, "user1", "bob", "traveled_to", "lisbon",
                 valid_until=(date.today() - timedelta(days=30)).isoformat())

        counts = get_fact_count(conn, "user1")
        assert (
            counts["current"] + counts["expired"] + counts["superseded"]
            == counts["total"]
        )

    def test_invalidate_then_replace_reads_as_superseded(self, conn):
        """A documented residual, pinned so a change to it is visible.

        `add_fact` only supersedes rows still open, so nothing superseded
        this one — it was invalidated and a new value happened to follow.
        Telling the two apart needs the audit trail, which the counter
        deliberately does not read. Health metric, not an audit.
        """
        fact_id = add_fact(conn, "user1", "bob", "works_at", "acme")
        invalidate_fact(conn, "user1", fact_id,
                        ended=(date.today() - timedelta(days=1)).isoformat())
        add_fact(conn, "user1", "bob", "works_at", "globex")

        counts = get_fact_count(conn, "user1")
        assert counts["superseded"] == 1
        assert counts["expired"] == 0

    def test_a_superseded_fact_whose_replacement_lapsed_reads_as_expired(self, conn):
        """The other direction of the same residual."""
        add_fact(conn, "user1", "bob", "works_at", "acme")
        replacement = add_fact(conn, "user1", "bob", "works_at", "globex")
        invalidate_fact(conn, "user1", replacement,
                        ended=(date.today() - timedelta(days=1)).isoformat())

        counts = get_fact_count(conn, "user1")
        assert counts["current"] == 0
        assert counts["superseded"] == 0
        assert counts["expired"] == 2

    def test_counts_are_scoped_to_the_user(self, conn):
        add_fact(conn, "user1", "bob", "knows", "python")
        add_fact(conn, "user2", "carol", "knows", "rust")
        add_fact(conn, "user2", "carol", "traveled_to", "lisbon",
                 valid_until=(date.today() - timedelta(days=1)).isoformat())

        counts = get_fact_count(conn, "user1")
        assert counts == {
            "total": 1, "current": 1, "expired": 0, "superseded": 0,
        }


class TestFormatFactsForPrompt:
    def test_basic_format(self, conn):
        add_fact(conn, "user1", "bob", "works_at", "acme",
                 valid_from="2025-06-01")
        add_fact(conn, "user1", "bob", "knows", "python")

        facts = get_current_facts(conn, "user1")
        text = format_facts_for_prompt(facts)
        assert "bob works_at acme (since 2025-06-01)" in text
        assert "bob knows python" in text

    def test_temporary_marker(self, conn):
        # A future valid_until so the fact is still "current" and carries the
        # [temporary] marker. Computed (not hardcoded) so it can't rot past the
        # date the way a literal "2026-07-01" did.
        future = (date.today() + timedelta(days=30)).isoformat()
        add_fact(conn, "user1", "bob", "staying_in", "lisbon",
                 valid_until=future)

        facts = get_current_facts(conn, "user1")
        text = format_facts_for_prompt(facts)
        assert "[temporary]" in text

    def test_empty_facts(self):
        assert format_facts_for_prompt([]) == ""


class TestNormalize:
    def test_lowercase_and_strip(self):
        assert _normalize("  Bob  ") == "bob"

    def test_preserves_known_predicates(self):
        """Known predicates pass through unchanged (lowercase only)."""
        for pred in SINGLE_VALUED_PREDICATES:
            assert _normalize(pred) == pred
        for pred in TEMPORARY_PREDICATES:
            assert _normalize(pred) == pred

    def test_collapses_inner_whitespace(self):
        assert _normalize("Acme  Corp\t Labs") == "acme corp labs"

    def test_freeform_predicates_normalized(self):
        assert _normalize("Allergic_To") == "allergic_to"
        assert _normalize("  ENJOYS  ") == "enjoys"


class TestFactSimilarity:
    def test_identical_strings(self):
        assert _fact_similarity("allergic_to sesame seeds", "allergic_to sesame seeds") == 1.0

    def test_completely_different(self):
        assert _fact_similarity("allergic_to sesame seeds", "lives_in lisbon") == 0.0

    def test_partial_overlap(self):
        sim = _fact_similarity("allergic_to sesame_seeds", "allergic_to sesame seeds")
        # Words: {allergic_to, sesame_seeds} vs {allergic_to, sesame, seeds}
        # Intersection: {allergic_to} = 1, Union: 4 → 0.25
        assert 0.0 < sim < 0.5

    def test_empty_string(self):
        assert _fact_similarity("", "something") == 0.0
        assert _fact_similarity("something", "") == 0.0

    def test_high_similarity(self):
        sim = _fact_similarity("works_at acme corp", "works_at acme corporation")
        # 2 of 3 vs 2 of 3 shared words → moderate
        assert sim > 0.4


class TestFuzzyDedup:
    def test_near_duplicate_with_word_variant_inserts(self, conn):
        """`sesame seed` and `sesame seeds` are different tokens — not deduped."""
        id1 = add_fact(conn, "user1", "bob", "allergic_to", "sesame seeds")
        id2 = add_fact(conn, "user1", "bob", "allergic_to", "sesame seed")
        assert id1 is not None
        # Tokens {tree, nut} vs {tree, nuts} — neither is a subset, Jaccard
        # 1/3 < 0.6 → both insert. Word-boundary precision is the trade-off
        # for the tighter token-subset rule.
        assert id2 is not None

    def test_high_overlap_deduped(self, conn):
        """High word overlap triggers dedup."""
        id1 = add_fact(conn, "user1", "bob", "allergic_to", "sesame seeds and peanuts")
        # Same words, slightly different phrasing
        id2 = add_fact(conn, "user1", "bob", "allergic_to", "peanuts and sesame seeds")
        assert id1 is not None
        assert id2 is None  # Same words, Jaccard=1.0

    def test_different_predicate_object_inserted(self, conn):
        """Completely different predicate+object is inserted normally."""
        id1 = add_fact(conn, "user1", "bob", "allergic_to", "sesame seeds")
        id2 = add_fact(conn, "user1", "bob", "lives_in", "lisbon")
        assert id1 is not None
        assert id2 is not None

    def test_same_fact_different_subject_inserted(self, conn):
        """Same predicate+object but different subject → not deduped."""
        id1 = add_fact(conn, "user1", "bob", "allergic_to", "sesame seeds")
        id2 = add_fact(conn, "user1", "felix", "allergic_to", "sesame seeds")
        assert id1 is not None
        assert id2 is not None

    def test_same_fact_different_user_inserted(self, conn):
        """Same everything but different user_id → not deduped."""
        id1 = add_fact(conn, "user1", "bob", "allergic_to", "sesame seeds")
        id2 = add_fact(conn, "user2", "bob", "allergic_to", "sesame seeds")
        assert id1 is not None
        assert id2 is not None

    def test_predicate_variant_inserted(self, conn):
        """Predicate variants are never compared — the near-match query
        filters on an equal predicate, so `is_allergic_to` and
        `allergic_to` are different buckets and both rows insert.

        This is acceptable: the extraction prompt guides consistent
        naming. Characterization, not a regression guard — it passed
        before the ISSUE-236 fixes too. Dropping the predicate filter
        *from the current code* would flip it, since the objects are
        identical and would trip the token-subset fast path, but under a
        full revert the in-loop `row[1] == predicate` guard is back and
        both rows insert anyway. The two tests below are the guards.
        """
        id1 = add_fact(conn, "user1", "bob", "allergic_to", "sesame seeds")
        id2 = add_fact(conn, "user1", "bob", "is_allergic_to", "sesame seeds")
        assert id1 is not None
        assert id2 is not None

    def test_opposing_predicates_on_same_object_both_insert(self, conn):
        """`acquired X` then `disposed_of X` must both land.

        Regression test for the predicate-collision bug. The near-match
        query filters on an equal predicate and `_fact_similarity`
        compares objects only. Fold the predicate back into the compared
        string — the pre-fix shape — and the concatenated forms score
        4/6 = 0.667, over the 0.6 threshold, so the disposal is dropped
        as a near-duplicate. `add_fact` then returns None, the CLI
        reports "Duplicate fact, skipped" as a success, and the graph
        goes on asserting ownership of a disposed-of object.

        `valid_from` is today on purpose: both predicates are in
        AUTO_EXPIRE_PREDICATES, so a hardcoded past date sets
        `valid_until` behind the near-match query's `valid_until > today`
        filter. The first row would then be invisible to the second
        call and the test would pass without exercising dedup at all.
        """
        today = date.today().isoformat()
        id1 = add_fact(conn, "user1", "bob", "acquired", "brass arc desk lamp",
                       valid_from=today)
        id2 = add_fact(conn, "user1", "bob", "disposed_of", "brass arc desk lamp",
                       valid_from=today)
        assert id1 is not None
        assert id2 is not None

        # The disposal has to be readable, not merely inserted.
        predicates = {f.predicate for f in get_current_facts(conn, "user1", subject="bob")}
        assert predicates == {"acquired", "disposed_of"}

    def test_same_predicate_partial_object_overlap_both_insert(self, conn):
        """Objects are compared alone; the predicate is not folded back in.

        This pins the *other* half of the fix. The predicate filter can't
        catch this case — both facts share a predicate, so they land in
        the same bucket either way — and only `_fact_similarity` being
        called on objects rather than on `f"{predicate} {object}"` keeps
        them apart.

        Objects alone: {red, desk, lamp} vs {blue, desk, lamp} is
        2 shared over 4 union = 0.5, under the 0.6 threshold, so both
        insert. Fold the shared predicate into both sides and the same
        pair becomes 3/5 = 0.6, which meets the threshold and drops the
        blue pen. Neither object is a token subset of the other, so the
        fast path stays out of it.
        """
        obj_a, obj_b = "red desk lamp", "blue desk lamp"

        # The guard only bites while the threshold sits between these two
        # scores. Tune it past either and the asserts below stay green
        # while proving nothing, so pin the straddle rather than the pair.
        assert _fact_similarity(obj_a, obj_b) < FUZZY_DEDUP_THRESHOLD
        assert _fact_similarity(
            f"acquired {obj_a}", f"acquired {obj_b}"
        ) >= FUZZY_DEDUP_THRESHOLD

        today = date.today().isoformat()
        id1 = add_fact(conn, "user1", "bob", "acquired", obj_a, valid_from=today)
        id2 = add_fact(conn, "user1", "bob", "acquired", obj_b, valid_from=today)
        assert id1 is not None
        assert id2 is not None

    def test_freeform_predicate_inserted(self, conn):
        """Freeform predicates not in any known set are accepted."""
        fact_id = add_fact(conn, "user1", "bob", "enjoys", "hiking")
        assert fact_id is not None
        fact = get_fact(conn, fact_id)
        assert fact.predicate == "enjoys"
        assert fact.object == "hiking"

    def test_freeform_predicate_is_multi_valued(self, conn):
        """Unknown predicates don't supersede — they're multi-valued by default."""
        id1 = add_fact(conn, "user1", "bob", "enjoys", "hiking")
        id2 = add_fact(conn, "user1", "bob", "enjoys", "cooking")
        fact1 = get_fact(conn, id1)
        fact2 = get_fact(conn, id2)
        assert fact1.valid_until is None  # Both current
        assert fact2.valid_until is None

    def test_substring_object_collapses_refined_value(self, conn):
        """Same predicate, refined object — substring fast-path catches it."""
        id1 = add_fact(conn, "user1", "bob", "uses_tech", "python")
        id2 = add_fact(conn, "user1", "bob", "uses_tech", "python 3")
        assert id1 is not None
        assert id2 is None  # "python" ⊂ "python 3" (same predicate)

    def test_substring_object_collapses_added_qualifier(self, conn):
        # Use a multi-valued predicate so substring fires before supersession.
        id1 = add_fact(conn, "user1", "bob", "owns", "acme")
        id2 = add_fact(conn, "user1", "bob", "owns", "acme corp")
        assert id1 is not None
        assert id2 is None  # "acme" ⊂ "acme corp" (same predicate)

    def test_morning_vs_weekly_briefings_does_not_merge(self, conn):
        """Spec example: ("morning briefings", "weekly briefings") — must NOT merge.

        Tokens (incl. predicate): {prefers, morning, briefings} vs
        {prefers, weekly, briefings}. Jaccard = 2/4 = 0.5 < 0.6.
        """
        id1 = add_fact(conn, "user1", "bob", "prefers", "morning briefings")
        id2 = add_fact(conn, "user1", "bob", "prefers", "weekly briefings")
        assert id1 is not None
        assert id2 is not None

    def test_substring_does_not_merge_unrelated(self, conn):
        """Genuinely different objects don't merge."""
        id1 = add_fact(conn, "user1", "bob", "prefers", "morning briefings")
        id2 = add_fact(conn, "user1", "bob", "prefers", "evening summaries")
        assert id1 is not None
        # No shared content tokens; Jaccard 1/4 = 0.25 < 0.6 → inserted.
        assert id2 is not None

    def test_substring_scoped_to_predicate(self, conn):
        """Different predicates must not substring-merge even if objects share text."""
        id1 = add_fact(conn, "user1", "bob", "allergic_to", "sesame seeds")
        # Different predicate ("is_allergic_to" was the spec's example): the
        # substring path is scoped to identical predicates, so this is
        # judged by Jaccard alone.
        id2 = add_fact(conn, "user1", "bob", "is_allergic_to", "sesame seeds")
        assert id1 is not None
        assert id2 is not None


class TestFindDuplicate:
    """`find_duplicate` names the row `add_fact` declines a fact for, read-only."""

    def _future(self, days):
        return (date.today() + timedelta(days=days)).isoformat()

    def test_exact_current_match(self, conn):
        fid = add_fact(conn, "alice", "alice", "visiting", "lisbon",
                       valid_until=self._future(30))
        match = find_duplicate(conn, "alice", "Alice", "visiting", "Lisbon")
        assert match.fact.id == fid
        assert match.match_type == "exact"
        assert match.candidate_ended is False

    def test_near_duplicate_of_a_different_object(self, conn):
        fid = add_fact(conn, "alice", "alice", "interested_in", "lisbon trip",
                       valid_until=self._future(30))
        match = find_duplicate(conn, "alice", "alice", "interested_in", "lisbon")
        assert match.fact.id == fid
        assert match.fact.object == "lisbon trip"
        assert match.match_type == "token_subset"

    def test_jaccard_match(self, conn):
        # 3 shared of 5 tokens, neither a subset of the other.
        fid = add_fact(conn, "alice", "bob", "uses_tech", "python java go rust")
        match = find_duplicate(conn, "alice", "bob", "uses_tech", "python java go ruby")
        assert match.fact.id == fid
        assert match.match_type == "jaccard"

    def test_identical_ended_row_is_a_history_match(self, conn):
        fid = add_fact(conn, "alice", "alice", "worked_at", "initech",
                       valid_until="2020-06-30")
        match = find_duplicate(conn, "alice", "alice", "worked_at", "initech",
                               valid_until="2020-06-30")
        assert match.fact.id == fid
        assert match.match_type == "history"
        assert match.candidate_ended is True

    def test_the_longest_lived_exact_row_is_the_match(self, conn):
        dated = add_fact(conn, "alice", "alice", "visiting", "lisbon",
                         valid_from="2026-01-01", valid_until=self._future(30))
        conn.execute(
            "INSERT INTO knowledge_facts (user_id, subject, predicate, object) "
            "VALUES ('alice', 'alice', 'visiting', 'lisbon')"
        )
        match = find_duplicate(conn, "alice", "alice", "visiting", "lisbon")
        assert match.fact.id != dated
        assert match.fact.valid_until is None

    def test_a_changed_single_value_is_no_duplicate(self, conn):
        """The sleep cycle's lookup follows add_fact's exact rule (ISSUE-1195)."""
        add_fact(conn, "alice", "alice", "has_role", "engineer")
        assert find_duplicate(conn, "alice", "alice", "has_role", "senior engineer") is None
        match = find_duplicate(conn, "alice", "alice", "has_role", "Engineer ")
        assert match.match_type == "exact"

    def test_a_temporary_single_valued_fact_still_matches_near(self, conn):
        fid = add_fact(conn, "alice", "alice", "has_status", "on leave", temporary=True)
        match = find_duplicate(conn, "alice", "alice", "has_status", "on leave abroad",
                               temporary=True)
        assert match.fact.id == fid
        assert match.match_type == "token_subset"

    def test_writes_nothing(self, conn):
        add_fact(conn, "alice", "bob", "uses_tech", "python java")
        before = conn.execute(
            "SELECT (SELECT COUNT(*) FROM knowledge_facts), "
            "(SELECT COUNT(*) FROM knowledge_facts_audit)"
        ).fetchone()
        assert find_duplicate(conn, "alice", "bob", "uses_tech", "python java rust")
        after = conn.execute(
            "SELECT (SELECT COUNT(*) FROM knowledge_facts), "
            "(SELECT COUNT(*) FROM knowledge_facts_audit)"
        ).fetchone()
        assert tuple(before) == tuple(after)

    @pytest.mark.parametrize("candidate", [
        ("alice", "visiting", "lisbon", None, None),
        ("alice", "visiting", "lisbon old town", None, None),
        ("alice", "visiting", "porto", None, None),
        ("alice", "worked_at", "initech", None, "2020-06-30"),
        ("alice", "worked_at", "initech", "2019-01-01", "2020-06-30"),
        ("alice", "worked_at", "initrode", None, "2020-06-30"),
        ("alice", "interested_in", "porto trip", "2020-01-01", None),
        ("alice", "visiting", "lisbon", "2026-03-01", "2026-02-01"),
    ])
    def test_agrees_with_add_fact(self, conn, candidate):
        add_fact(conn, "alice", "alice", "visiting", "lisbon old town",
                 valid_until=self._future(30))
        add_fact(conn, "alice", "alice", "worked_at", "initech",
                 valid_until="2020-06-30")
        add_fact(conn, "alice", "alice", "interested_in", "porto trip",
                 valid_from="2020-01-01")
        subject, predicate, obj, start, end = candidate
        match = find_duplicate(conn, "alice", subject, predicate, obj,
                               valid_from=start, valid_until=end)
        inserted = add_fact(conn, "alice", subject, predicate, obj,
                            valid_from=start, valid_until=end)
        ends_before_start = bool(start and end and end < start)
        assert (match is not None) == (inserted is None and not ends_before_start)


class TestTokenize:
    def test_basic_words(self):
        assert _tokenize("Hello World") == {"hello", "world"}

    def test_underscored_words(self):
        assert _tokenize("project_alpha is active") == {"project_alpha", "is", "active"}

    def test_punctuation_stripped(self):
        tokens = _tokenize("What's happening with project_alpha?")
        assert "project_alpha" in tokens
        assert "what" in tokens
        assert "s" in tokens

    def test_mixed_case(self):
        assert _tokenize("Bob WORKS at Acme") == {"bob", "works", "at", "acme"}

    def test_empty_string(self):
        assert _tokenize("") == set()


class TestSelectRelevantFacts:
    def _make_fact(self, subject, predicate, obj, **kwargs):
        defaults = dict(
            id=0, user_id="user1", valid_from=None, valid_until=None,
            temporary=False, confidence=1.0, source_task_id=None,
            source_type="extracted", created_at="2026-04-01T00:00:00",
            updated_at="2026-04-01T00:00:00",
        )
        defaults.update(kwargs)
        return KnowledgeFact(
            subject=subject, predicate=predicate, object=obj, **defaults,
        )

    def test_identity_facts_always_included(self):
        facts = [
            self._make_fact("bob", "works_at", "acme"),
            self._make_fact("bob", "lives_in", "lisbon"),
            self._make_fact("project_alpha", "has_status", "active"),
        ]
        result = select_relevant_facts(facts, "unrelated prompt", "bob")
        assert len(result) == 2
        assert all(f.subject == "bob" for f in result)

    def test_subject_match_in_prompt(self):
        facts = [
            self._make_fact("project_alpha", "has_status", "active"),
            self._make_fact("project_beta", "has_status", "paused"),
        ]
        result = select_relevant_facts(
            facts, "How is project_alpha going?", "bob",
        )
        assert len(result) == 1
        assert result[0].subject == "project_alpha"

    def test_object_match_in_prompt(self):
        facts = [
            self._make_fact("project_alpha", "uses_tech", "svelte"),
            self._make_fact("project_beta", "uses_tech", "react"),
        ]
        result = select_relevant_facts(
            facts, "Tell me about our svelte projects", "bob",
        )
        assert len(result) == 1
        assert result[0].object == "svelte"

    def test_no_match_excluded(self):
        facts = [
            self._make_fact("project_gamma", "has_status", "archived"),
        ]
        result = select_relevant_facts(
            facts, "What's for lunch?", "bob",
        )
        assert len(result) == 0

    def test_identity_plus_matched(self):
        facts = [
            self._make_fact("bob", "works_at", "acme"),
            self._make_fact("acme", "has_status", "growing"),
            self._make_fact("project_beta", "has_status", "paused"),
        ]
        result = select_relevant_facts(
            facts, "Tell me about acme", "bob",
        )
        # bob (identity) + acme (subject match)
        assert len(result) == 2
        subjects = {f.subject for f in result}
        assert subjects == {"bob", "acme"}

    def test_empty_facts(self):
        result = select_relevant_facts([], "some prompt", "bob")
        assert result == []

    def test_max_facts_does_not_truncate_identity(self):
        """Identity facts are anchors — never truncated, even when over cap.
        Matched facts (subject/object in prompt) get cut instead.
        """
        facts = [
            self._make_fact("bob", "knows", "python", created_at="2026-01-01"),
            self._make_fact("bob", "knows", "go", created_at="2026-02-01"),
            self._make_fact("bob", "works_at", "acme", created_at="2026-03-01"),
        ]
        result = select_relevant_facts(
            facts, "anything", "bob", max_facts=2,
        )
        # All 3 identity facts kept — cap is a soft target when identity exceeds it.
        assert len(result) == 3
        assert all(f.subject == "bob" for f in result)

    def test_max_facts_prioritizes_identity_over_matched(self):
        facts = [
            self._make_fact("bob", "works_at", "acme"),
            self._make_fact("bob", "knows", "python"),
            self._make_fact("project_alpha", "has_status", "active"),
        ]
        result = select_relevant_facts(
            facts, "project_alpha update", "bob", max_facts=2,
        )
        # 2 identity facts saturate the cap; project_alpha is dropped.
        assert len(result) == 2
        assert all(f.subject == "bob" for f in result)

    def test_max_facts_zero_means_unlimited(self):
        facts = [
            self._make_fact("bob", "knows", f"lang{i}")
            for i in range(20)
        ]
        result = select_relevant_facts(
            facts, "anything", "bob", max_facts=0,
        )
        assert len(result) == 20

    def test_case_insensitive_matching(self):
        facts = [
            self._make_fact("project_alpha", "has_status", "active"),
        ]
        result = select_relevant_facts(
            facts, "What about Project_Alpha?", "bob",
        )
        assert len(result) == 1

    def test_multi_word_entity_partial_match(self):
        """A multi-word subject matches if any token appears in prompt."""
        facts = [
            self._make_fact("alice smith", "works_at", "acme"),
        ]
        result = select_relevant_facts(
            facts, "Send alice the report", "bob",
        )
        assert len(result) == 1

    def test_user_id_match_is_case_insensitive(self):
        facts = [
            self._make_fact("bob", "works_at", "acme"),
        ]
        result = select_relevant_facts(
            facts, "unrelated", "Bob",
        )
        assert len(result) == 1

    def test_max_facts_matched_sorted_by_recency(self):
        facts = [
            self._make_fact("bob", "works_at", "acme"),  # identity
            self._make_fact("project_old", "uses_tech", "python",
                           created_at="2025-01-01"),
            self._make_fact("project_new", "uses_tech", "python",
                           created_at="2026-04-01"),
        ]
        result = select_relevant_facts(
            facts, "python projects", "bob", max_facts=2,
        )
        # 1 identity + 1 matched (most recent)
        assert len(result) == 2
        non_identity = [f for f in result if f.subject != "bob"]
        assert len(non_identity) == 1
        assert non_identity[0].subject == "project_new"

    def test_ephemeral_user_fact_not_auto_identity(self):
        """ISSUE-109 lever 2: a user-subject fact with an ephemeral predicate
        is NOT force-loaded as identity — it must earn its place via relevance."""
        facts = [
            self._make_fact("bob", "interested_in", "orion eco"),
            self._make_fact("bob", "decided", "sell clamp lamp"),
        ]
        result = select_relevant_facts(facts, "what's the weather today?", "bob")
        assert result == []

    def test_ephemeral_user_fact_included_when_relevant(self):
        """Demoted ephemeral facts still surface when the prompt is about them."""
        facts = [
            self._make_fact("bob", "interested_in", "orion eco"),
        ]
        result = select_relevant_facts(
            facts, "should I buy the orion pen?", "bob",
        )
        assert len(result) == 1
        assert result[0].object == "orion eco"

    def test_durable_user_facts_still_identity_when_ephemeral_demoted(self):
        """Durable identity facts stay always-on; only ephemeral ones demote."""
        facts = [
            self._make_fact("bob", "works_at", "acme"),
            self._make_fact("bob", "speaks", "portuguese"),
            self._make_fact("bob", "completed", "project-x"),
            self._make_fact("bob", "acquired", "arc desk lamp"),
        ]
        result = select_relevant_facts(facts, "unrelated prompt", "bob")
        objects = {f.object for f in result}
        assert objects == {"acme", "portuguese"}


class TestKnowledgeFactsAudit:
    def test_insert_writes_audit_row(self, conn):
        fact_id = add_fact(conn, "alice", "bob", "uses_tech", "python")
        rows = get_fact_history(conn, "alice")
        assert len(rows) == 1
        assert rows[0].op == "insert"
        assert rows[0].fact_id == fact_id
        assert rows[0].before_json is None
        assert rows[0].after_json is not None
        assert "python" in rows[0].after_json

    def test_supersede_writes_audit_row(self, conn):
        a = add_fact(conn, "alice", "bob", "works_at", "acme")
        add_fact(conn, "alice", "bob", "works_at", "globex")
        ops = [r.op for r in get_fact_history(conn, "alice")]
        # Two inserts + one supersede on the prior row.
        assert ops.count("insert") == 2
        assert ops.count("supersede") == 1
        # Supersede row points at the old fact.
        sup = next(r for r in get_fact_history(conn, "alice") if r.op == "supersede")
        assert sup.fact_id == a
        assert sup.before_json is not None
        assert "acme" in sup.before_json

    def test_fuzzy_dedup_skip_writes_audit_row(self, conn):
        # 3-of-4 token overlap → Jaccard 0.75 ≥ 0.7 threshold. Use a
        # multi-valued predicate so fuzzy fires before supersession.
        first = add_fact(conn, "alice", "bob", "uses_tech", "python java")
        second = add_fact(conn, "alice", "bob", "uses_tech", "python java rust")
        # First inserted, second skipped via fuzzy dedup.
        assert first is not None
        assert second is None
        ops = [r.op for r in get_fact_history(conn, "alice")]
        assert "fuzzy_dedup_skip" in ops
        skip = next(r for r in get_fact_history(conn, "alice") if r.op == "fuzzy_dedup_skip")
        # Audit row points at the existing fact it collided with.
        assert skip.fact_id == first

    def test_invalidate_writes_audit_row(self, conn):
        fact_id = add_fact(conn, "alice", "bob", "uses_tech", "python")
        invalidate_fact(conn, "alice", fact_id, ended="2026-04-01")
        ops = [r.op for r in get_fact_history(conn, "alice")]
        assert "invalidate" in ops

    def test_delete_writes_audit_row(self, conn):
        fact_id = add_fact(conn, "alice", "bob", "uses_tech", "python")
        delete_fact(conn, "alice", fact_id)
        ops = [r.op for r in get_fact_history(conn, "alice")]
        assert "delete" in ops

    def test_history_filter_by_entity(self, conn):
        add_fact(conn, "alice", "bob", "uses_tech", "python")
        add_fact(conn, "alice", "felix", "lives_in", "lisbon")
        rows = get_fact_history(conn, "alice", entity="felix")
        assert len(rows) == 1
        assert "felix" in (rows[0].after_json or "")

    def test_cleanup_old_audit_rows_skips_when_zero(self, conn):
        add_fact(conn, "alice", "bob", "uses_tech", "python")
        n = cleanup_old_audit_rows(conn, "alice", 0)
        assert n == 0
        # Row still there.
        assert len(get_fact_history(conn, "alice")) == 1

    def test_cleanup_old_audit_rows_deletes_old(self, conn):
        # Insert audit row directly with a synthetic ts in the far past.
        ensure_table(conn)
        conn.execute(
            "INSERT INTO knowledge_facts_audit "
            "(user_id, fact_id, op, before_json, after_json, ts) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("alice", 999, "insert", None, "{}", "2020-01-01 00:00:00"),
        )
        conn.commit()
        n = cleanup_old_audit_rows(conn, "alice", retention_days=1)
        assert n == 1


# The clock the validity rules read, held still. `add_fact` and
# `invalidate_fact` both ask `date.today()`, so a test of "current" that let
# the real clock in would change meaning as the calendar moved past its dates.
FROZEN_TODAY = "2026-06-01"


class _FrozenDate(date):
    @classmethod
    def today(cls):
        return cls.fromisoformat(FROZEN_TODAY)


@pytest.fixture
def frozen_today(monkeypatch):
    import istota.memory.knowledge_graph as kg
    monkeypatch.setattr(kg, "date", _FrozenDate)
    return FROZEN_TODAY


class TestInvalidateAFactWithAFutureEnd:
    """ISSUE-1080: a fact whose end is still ahead is current, so it can be ended.

    Every reader calls such a fact current (`get_current_facts`, the search
    provider, `get_fact_count`), and `invalidate_fact` used to answer "not
    found or already invalidated" for it.
    """

    def test_a_current_fact_with_a_future_end_is_ended(self, conn, frozen_today):
        fid = add_fact(conn, "alice", "alice", "has_status", "on leave",
                       valid_from="2026-05-01", valid_until="2026-09-01")
        assert [f.id for f in get_current_facts(conn, "alice")] == [fid]

        assert invalidate_fact(conn, "alice", fid, ended="2026-06-01") is True
        assert get_fact(conn, fid).valid_until == "2026-06-01"
        assert get_current_facts(conn, "alice") == []
        inv = next(r for r in get_fact_history(conn, "alice") if r.op == "invalidate")
        assert '"valid_until": "2026-09-01"' in inv.before_json

    def test_an_auto_expiring_fact_is_ended_on_today_by_default(self, conn, frozen_today):
        fid = add_fact(conn, "alice", "alice", "interested_in", "sailing",
                       valid_from="2026-05-20")
        assert get_fact(conn, fid).valid_until == "2026-08-18"

        assert invalidate_fact(conn, "alice", fid) is True
        assert get_fact(conn, fid).valid_until == FROZEN_TODAY

    def test_a_fact_that_has_ended_is_refused(self, conn, frozen_today):
        fid = add_fact(conn, "alice", "alice", "has_status", "on leave",
                       valid_from="2026-01-01", valid_until="2026-05-15")
        assert invalidate_fact(conn, "alice", fid, ended="2026-05-01") is False
        assert get_fact(conn, fid).valid_until == "2026-05-15"
        assert "not found or no longer current" in invalidation_refusal(
            conn, "alice", fid, "2026-05-01")

    def test_an_end_after_the_facts_own_end_never_lengthens_it(self, conn, frozen_today):
        fid = add_fact(conn, "alice", "alice", "has_status", "on leave",
                       valid_from="2026-05-01", valid_until="2026-09-01")
        assert invalidate_fact(conn, "alice", fid, ended="2026-10-01") is False
        assert get_fact(conn, fid).valid_until == "2026-09-01"
        assert "already ends on 2026-09-01" in invalidation_refusal(
            conn, "alice", fid, "2026-10-01")

    def test_an_end_before_the_start_is_refused(self, conn, frozen_today):
        fid = add_fact(conn, "alice", "alice", "works_at", "acme",
                       valid_from="2026-05-01")
        assert invalidate_fact(conn, "alice", fid, ended="2026-04-01") is False
        assert get_fact(conn, fid).valid_until is None
        assert "starts on 2026-05-01" in invalidation_refusal(
            conn, "alice", fid, "2026-04-01")

    def test_an_end_that_is_not_an_iso_date_is_refused(self, conn, frozen_today):
        # "yesterday" sorts after every ISO date, so stored as-is it would
        # leave the fact current forever while the call reported success.
        fid = add_fact(conn, "alice", "alice", "works_at", "acme")
        for ended in ("yesterday", "6/1/2026", "2026-02-31"):
            assert invalidate_fact(conn, "alice", fid, ended=ended) is False
            assert "YYYY-MM-DD" in invalidation_refusal(conn, "alice", fid, ended)
        assert get_fact(conn, fid).valid_until is None

    def test_a_start_that_is_not_an_iso_date_does_not_block_the_end(self, conn, frozen_today):
        # `valid_from` is stored as the extractor or the CLI gave it. Compared
        # raw, "April 2026" sorts after every ISO date and a time-of-day start
        # after its own day, and neither fact could be ended.
        loose = add_fact(conn, "alice", "alice", "works_at", "acme",
                         valid_from="April 2026")
        timed = add_fact(conn, "alice", "alice", "lives_in", "lisbon",
                         valid_from="2026-06-01T08:00")
        assert invalidate_fact(conn, "alice", loose) is True
        assert invalidate_fact(conn, "alice", timed) is True
        assert get_fact(conn, timed).valid_until == FROZEN_TODAY

    def test_a_fact_not_yet_started_is_refused_with_the_verb_that_withdraws_it(
        self, conn, frozen_today,
    ):
        # Ending it on its start would leave it current until then, since
        # "current" does not read valid_from.
        fid = add_fact(conn, "alice", "alice", "works_at", "globex",
                       valid_from="2026-07-01")
        assert invalidate_fact(conn, "alice", fid) is False
        assert get_fact(conn, fid).valid_until is None
        assert "use delete-fact" in invalidation_refusal(conn, "alice", fid, None)

    def test_the_write_rechecks_what_the_plan_checked(self, conn, frozen_today, monkeypatch):
        # A supersession landing between the plan and the write must win.
        import istota.memory.knowledge_graph as kg

        fid = add_fact(conn, "alice", "alice", "works_at", "acme")
        plan = kg._plan_invalidation(conn, "alice", fid, "2026-09-01")
        conn.execute("UPDATE knowledge_facts SET valid_until = ? WHERE id = ?",
                     (FROZEN_TODAY, fid))
        monkeypatch.setattr(kg, "_plan_invalidation", lambda *a: plan)
        assert invalidate_fact(conn, "alice", fid, ended="2026-09-01") is False
        assert get_fact(conn, fid).valid_until == FROZEN_TODAY

    def test_a_valid_call_has_no_refusal(self, conn, frozen_today):
        fid = add_fact(conn, "alice", "alice", "works_at", "acme",
                       valid_from="2026-05-01")
        assert invalidation_refusal(conn, "alice", fid, "2026-05-01") is None
        assert invalidation_refusal(conn, "alice", fid, None) is None
        assert invalidation_refusal(conn, "bob", fid, None) is not None


class TestSupersedeAValueWithAFutureEnd:
    """ISSUE-1081: a single-valued predicate's value that ends in the future
    is current, so a new value replaces it rather than standing beside it."""

    def test_a_new_value_closes_a_current_value_with_a_future_end(self, conn, frozen_today):
        old = add_fact(conn, "alice", "alice", "has_status", "on parental leave",
                       valid_from="2026-05-01", valid_until="2026-07-01")
        new = add_fact(conn, "alice", "alice", "has_status", "back at work")

        assert get_fact(conn, old).valid_until == FROZEN_TODAY
        assert [f.id for f in get_current_facts(conn, "alice")] == [new]
        sup = next(r for r in get_fact_history(conn, "alice") if r.op == "supersede")
        assert sup.fact_id == old
        assert '"valid_until": "2026-07-01"' in sup.before_json

    def test_it_is_closed_at_the_new_values_start(self, conn, frozen_today):
        old = add_fact(conn, "alice", "alice", "has_status", "on parental leave",
                       valid_from="2026-05-01", valid_until="2026-09-01")
        add_fact(conn, "alice", "alice", "has_status", "back at work",
                 valid_from="2026-06-15")
        assert get_fact(conn, old).valid_until == "2026-06-15"

    def test_a_value_ending_before_the_new_start_is_left_alone(self, conn, frozen_today):
        old = add_fact(conn, "alice", "alice", "has_status", "on parental leave",
                       valid_from="2026-05-01", valid_until="2026-06-10")
        add_fact(conn, "alice", "alice", "has_status", "back at work",
                 valid_from="2026-06-20")
        assert get_fact(conn, old).valid_until == "2026-06-10"
        assert "supersede" not in [r.op for r in get_fact_history(conn, "alice")]

    def test_an_ended_row_of_the_same_value_is_not_cut_short(self, conn, frozen_today):
        old = add_fact(conn, "alice", "alice", "works_at", "acme",
                       valid_from="2024-01-01", valid_until="2026-05-01")
        add_fact(conn, "alice", "alice", "works_at", "acme", valid_from="2025-01-01")
        assert get_fact(conn, old).valid_until == "2026-05-01"
        assert "supersede" not in [r.op for r in get_fact_history(conn, "alice")]

    def test_a_start_with_a_time_of_day_closes_the_old_value_on_that_day(
        self, conn, frozen_today,
    ):
        old = add_fact(conn, "alice", "alice", "has_status", "on leave",
                       valid_from="2026-01-01", valid_until="2027-06-01")
        new = add_fact(conn, "alice", "alice", "has_status", "back at work",
                       valid_from="2026-06-01T08:00")
        assert get_fact(conn, old).valid_until == FROZEN_TODAY
        assert [f.id for f in get_current_facts(conn, "alice")] == [new]

    def test_a_new_value_with_an_end_still_ahead_supersedes(self, conn, frozen_today):
        old = add_fact(conn, "alice", "alice", "has_status", "at the office")
        add_fact(conn, "alice", "alice", "has_status", "on parental leave",
                 valid_from="2026-05-15", valid_until="2026-09-01")
        assert get_fact(conn, old).valid_until == "2026-05-15"

    def test_a_start_that_is_not_a_date_supersedes_from_today(self, conn, frozen_today):
        old = add_fact(conn, "alice", "alice", "has_status", "on leave",
                       valid_from="2026-01-01", valid_until="2027-06-01")
        new = add_fact(conn, "alice", "alice", "has_status", "back at work",
                       valid_from="April 2026")
        assert get_fact(conn, old).valid_until == FROZEN_TODAY
        assert [f.id for f in get_current_facts(conn, "alice")] == [new]


class TestAHistoricalFactLeavesTheCurrentValueAlone:
    """ISSUE-1082: a fact that has already ended is history, and supersession
    never writes an interval that ends before it starts."""

    def test_an_ended_fact_does_not_supersede(self, conn, frozen_today):
        acme = add_fact(conn, "alice", "alice", "works_at", "acme",
                        valid_from="2024-03-01")
        initech = add_fact(conn, "alice", "alice", "works_at", "initech",
                           valid_from="2018-01-01", valid_until="2020-06-30")

        assert initech is not None
        assert get_fact(conn, acme).valid_until is None
        assert [f.object for f in get_current_facts(conn, "alice")] == ["acme"]
        assert [f.object for f in get_facts_as_of(conn, "alice", "2025-01-01")] == ["acme"]
        assert [f.object for f in get_facts_as_of(conn, "alice", "2019-01-01")] == ["initech"]
        assert [r.op for r in get_fact_history(conn, "alice")] == ["insert", "insert"]

    def test_a_fact_ending_today_has_ended(self, conn, frozen_today):
        acme = add_fact(conn, "alice", "alice", "works_at", "acme")
        add_fact(conn, "alice", "alice", "works_at", "initech",
                 valid_from="2026-01-01", valid_until=FROZEN_TODAY)
        assert get_fact(conn, acme).valid_until is None

    def test_a_value_starting_after_the_new_start_is_not_closed_before_it(
        self, conn, frozen_today,
    ):
        acme = add_fact(conn, "alice", "alice", "works_at", "acme",
                        valid_from="2024-03-01")
        add_fact(conn, "alice", "alice", "works_at", "globex",
                 valid_from="2023-01-01")
        assert get_fact(conn, acme).valid_until is None
        assert "supersede" not in [r.op for r in get_fact_history(conn, "alice")]

    def test_a_value_with_the_same_start_is_replaced(self, conn, frozen_today):
        # A same-day correction: the old value gets an empty interval, which
        # ends on its start rather than before it.
        acme = add_fact(conn, "alice", "alice", "works_at", "acme",
                        valid_from="2026-05-01")
        globex = add_fact(conn, "alice", "alice", "works_at", "globex",
                          valid_from="2026-05-01")
        assert get_fact(conn, acme).valid_until == "2026-05-01"
        assert [f.id for f in get_current_facts(conn, "alice")] == [globex]

    def test_a_value_whose_start_is_not_a_date_is_still_replaced(self, conn, frozen_today):
        acme = add_fact(conn, "alice", "alice", "works_at", "acme",
                        valid_from="spring 2024")
        add_fact(conn, "alice", "alice", "works_at", "globex",
                 valid_from="2026-05-01")
        assert get_fact(conn, acme).valid_until == "2026-05-01"

    def test_an_auto_expiring_fact_with_a_timed_start_anchors_on_that_day(
        self, conn, frozen_today,
    ):
        # Anchored on today, the default end fell before the start and the
        # backwards-interval check dropped a valid fact.
        fid = add_fact(conn, "alice", "alice", "traveled_to", "lisbon",
                       valid_from="2026-09-01T09:00")
        assert fid is not None
        assert get_fact(conn, fid).valid_until == "2026-11-30"

    def test_a_fact_that_ends_before_it_starts_is_not_stored(self, conn, frozen_today):
        acme = add_fact(conn, "alice", "alice", "works_at", "acme")
        assert add_fact(conn, "alice", "alice", "works_at", "initech",
                        valid_from="2020-06-30", valid_until="2018-01-01") is None
        assert get_fact(conn, acme).valid_until is None
        assert [f.object for f in get_entity_timeline(conn, "alice", "alice")] == ["acme"]


class TestAnEndedFactIsDedupedAsHistory:
    """ISSUE-1084: a fact that arrives already ended is a duplicate of an
    identical ended row, and is compared with ended rows rather than with
    the current ones."""

    def test_the_same_ended_fact_is_stored_once(self, conn, frozen_today):
        ids = [
            add_fact(conn, "alice", "alice", "traveled_to", "lisbon",
                     valid_from="2025-05-01", valid_until="2025-05-10")
            for _ in range(3)
        ]
        assert ids[0] is not None
        assert ids[1:] == [None, None]
        assert get_fact_count(conn, "alice")["total"] == 1

    def test_an_auto_expired_fact_with_an_old_start_is_stored_once(self, conn, frozen_today):
        first = add_fact(conn, "alice", "alice", "traveled_to", "lisbon",
                         valid_from="2025-05-01")
        assert get_fact(conn, first).valid_until == "2025-07-30"
        assert add_fact(conn, "alice", "alice", "traveled_to", "lisbon",
                        valid_from="2025-05-01") is None

    def test_an_ended_fact_with_no_start_is_stored_once(self, conn, frozen_today):
        assert add_fact(conn, "alice", "alice", "has_role", "treasurer",
                        valid_until="2025-01-01") is not None
        assert add_fact(conn, "alice", "alice", "has_role", "treasurer",
                        valid_until="2025-01-01") is None

    def test_a_different_interval_is_another_fact(self, conn, frozen_today):
        add_fact(conn, "alice", "alice", "traveled_to", "lisbon",
                 valid_from="2025-05-01", valid_until="2025-05-10")
        assert add_fact(conn, "alice", "alice", "traveled_to", "lisbon",
                        valid_from="2026-02-01", valid_until="2026-02-07") is not None

    def test_an_ended_fact_is_not_a_duplicate_of_the_current_one(self, conn, frozen_today):
        add_fact(conn, "alice", "alice", "works_at", "acme corp",
                 valid_from="2024-03-01")
        exact = add_fact(conn, "alice", "alice", "works_at", "acme corp",
                         valid_from="2015-01-01", valid_until="2017-06-30")
        near = add_fact(conn, "alice", "alice", "works_at", "acme",
                        valid_from="2015-01-01", valid_until="2017-06-30")
        assert exact is not None
        assert near is not None
        assert [f.object for f in get_current_facts(conn, "alice")] == ["acme corp"]

    def test_an_ended_fact_inside_a_current_ones_period_is_a_duplicate(
        self, conn, frozen_today,
    ):
        add_fact(conn, "alice", "alice", "interested_in", "rust")
        assert add_fact(conn, "alice", "alice", "interested_in", "rust",
                        valid_from="2026-02-01") is None
        assert add_fact(conn, "alice", "alice", "interested_in", "rust lang",
                        valid_from="2026-02-01") is None
        assert get_fact_count(conn, "alice")["total"] == 1
