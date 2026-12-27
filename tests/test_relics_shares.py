"""A shared relic in the store: what a visitor is served, the frozen copy, and everything that ends a share."""

import hashlib
import os
import re
import sqlite3

import pytest

from istota import db, user_profiles
from istota.config import UserConfig
from istota.credentials import store as credentials
from istota.lib.tokens import hash_token
from istota.maintenance import removal_archive
from istota.relics import store
from istota.webui import auth

FIRST = b"<!doctype html><h1>First</h1>"
SECOND = b"<!doctype html><h1>Second</h1>"


@pytest.fixture(autouse=True)
def master_key(monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)


@pytest.fixture
def config(make_config, tmp_path):
    (tmp_path / "state").mkdir()
    cfg = make_config(
        db_path=tmp_path / "state" / "istota.db", workspace_mount_path=None,
        users={"alice": UserConfig(), "bob": UserConfig()},
    )
    db.init_db(cfg.db_path)
    for user in ("alice", "bob"):
        user_profiles.ensure_profile(cfg.db_path, user)
    return cfg


@pytest.fixture
def path(config):
    return config.db_path


@pytest.fixture
def relic(path):
    return save(path, FIRST)


def save(path, content, user="alice", slug="trip", title="Trip"):
    return store.save(path, user, slug=slug, title=title, source_path=f"{slug}.html", content=content,
                      max_per_user=50)


BOB = store.Reader("user", "bob")
FAMILY = store.Reader("group", "family")


def share(path, relic, *, content=FIRST, follows=False, days=30, via="web", readers=(), by_link=True, together=False):
    """Share ``relic`` as its owner does who was shown ``content``."""
    with db.get_db(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        made = store.share(conn, path, relic.user_id, relic.id, digest=hashlib.sha256(content).hexdigest(),
                           follows=follows, days=days, via=via, readers=readers, by_link=by_link, together=together)
    store.drop_old_copies(path, relic.id)
    return made


def served(path, token):
    """What a visitor with ``token`` is served, or None."""
    found = store.share_for_token(path, token)
    return found and store.shared_document(path, found)


def _rows(path, sql="SELECT * FROM relic_shares", *params):
    with db.get_db(path) as conn:
        return [dict(row) for row in conn.execute(sql, params)]


def _secrets(path):
    return _rows(path, "SELECT * FROM secrets WHERE service = 'relic_share'")


def _files(path):
    return sorted(os.listdir(store.relics_dir(path)))


def _reader_rows(path):
    return [(row["kind"], row["name"]) for row in _rows(path, "SELECT * FROM relic_share_readers ORDER BY kind, name")]


def _nothing_left(path):
    return _rows(path) == _secrets(path) == _reader_rows(path) == [] and not [f for f in _files(path) if "shared" in f]


# --- the token ---------------------------------------------------------------


def test_the_token_is_kept_sealed_and_looked_up_by_its_digest(path, relic):
    made, token = share(path, relic)
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
    [row] = _rows(path)
    assert row["token_hash"] == hash_token(token)
    # The page's own code can read its address, so that one has another key.
    key = store.frame_key(token)
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", key) and key != token
    assert row["frame_hash"] == hash_token(key)
    [secret] = _secrets(path)
    assert (secret["user_id"], secret["key"]) == ("alice", made.id)
    dump = b"".join(path.with_name(f).read_bytes() for f in os.listdir(path.parent) if f.startswith(path.name))
    assert token.encode() not in dump and key.encode() not in dump
    # The owner can copy the link again.
    assert store.share_token(path, made) == token
    assert made.id != relic.id and store.valid_id(made.id)


def test_each_value_opens_its_own_half(path, relic):
    made, token = share(path, relic)
    key = store.frame_key(token)
    assert store.share_for_token(path, token) == made
    assert store.share_for_frame(path, key) == made
    assert store.share_for_token(path, key) is None
    assert store.share_for_frame(path, token) is None
    for wrong in ("", "x" * 43, token[:-1], token + "A", "é" * 43, "a" * 5000, made.id, relic.id):
        assert store.share_for_token(path, wrong) is None
        assert store.share_for_frame(path, wrong) is None


def test_without_a_master_key_nothing_is_shared(path, relic, monkeypatch):
    monkeypatch.delenv("ISTOTA_SECRET_KEY")
    with pytest.raises(store.RelicError) as refused:
        share(path, relic)
    assert refused.value.reason == "no_key"
    assert _nothing_left(path)


# --- what is shared ------------------------------------------------------------


def test_what_the_person_saw_is_what_is_shared(path, relic):
    save(path, SECOND)
    with pytest.raises(store.RelicError) as refused:
        share(path, relic, content=FIRST)
    assert refused.value.reason == "changed"
    assert _nothing_left(path)


@pytest.mark.parametrize("follows", [False, True])
def test_the_bytes_are_checked_and_not_the_row(path, relic, follows):
    """After a crash the row's digest can be behind its file."""
    (store.relics_dir(path) / f"{relic.id}.html").write_bytes(SECOND)
    with pytest.raises(store.RelicError) as refused:
        share(path, relic, content=FIRST, follows=follows)
    assert refused.value.reason == "changed"
    _made, token = share(path, relic, content=SECOND, follows=follows)
    assert served(path, token) == SECOND


def test_this_version_is_what_a_visitor_gets_for_good(path, relic):
    _made, token = share(path, relic)
    save(path, SECOND, title="Trip with the hotel bill")
    store.reconcile(path)
    assert served(path, token) == FIRST
    # The title is part of what was shown to the owner.
    assert store.share_for_token(path, token).title == "Trip"


def test_this_and_later_versions_goes_with_the_relic(path, relic):
    made, token = share(path, relic, follows=True)
    save(path, SECOND, title="Trip, new")
    assert served(path, token) == SECOND
    assert store.share_for_token(path, token).title == "Trip, new"
    assert made.follows and not [f for f in _files(path) if "shared" in f]


@pytest.mark.parametrize("harm", ["missing", "swapped", "a link"])
def test_a_lost_copy_is_refused_and_never_replaced_by_the_live_page(path, relic, harm):
    _made, token = share(path, relic)
    [copy] = [store.relics_dir(path) / f for f in _files(path) if "shared" in f]
    copy.unlink()
    if harm == "swapped":
        copy.write_bytes(SECOND)
    elif harm == "a link":
        copy.symlink_to(store.relics_dir(path) / f"{relic.id}.html")
    assert served(path, token) is None
    assert store.share_of(path, "alice", relic.id).missing is (harm != "swapped")
    store.reconcile(path)
    assert served(path, token) is None


def test_a_crash_between_the_copy_and_the_row_changes_nothing_for_a_visitor(path, relic):
    _made, token = share(path, relic)
    save(path, SECOND)
    with pytest.raises(sqlite3.IntegrityError), db.get_db(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        store.share(conn, path, "alice", relic.id, digest=hashlib.sha256(SECOND).hexdigest(), follows=False,
                    days=30, via="web", readers=(), by_link=True, together=False)
        raise sqlite3.IntegrityError("the process went away here")
    assert served(path, token) == FIRST
    _age_files(path)
    store.reconcile(path)
    assert served(path, token) == FIRST
    assert len([f for f in _files(path) if "shared" in f]) == 1


def _age_files(path):
    for name in _files(path):
        os.utime(store.relics_dir(path) / name, (1, 1))


def test_sharing_again_keeps_the_link(path, relic):
    made, token = share(path, relic, days=7)
    save(path, SECOND, title="Trip 2")
    assert served(path, token) == FIRST
    again, same = share(path, relic, content=SECOND, days=None)
    assert (again.id, same) == (made.id, token)
    assert (again.title, again.expires_at) == ("Trip 2", None)
    assert served(path, token) == SECOND
    assert len(_rows(path)) == len(_secrets(path)) == 1
    # The copy nobody is served any more is gone at once.
    assert len([f for f in _files(path) if "shared" in f]) == 1


def test_a_link_can_be_turned_from_one_kind_to_the_other(path, relic):
    _made, token = share(path, relic)
    share(path, relic, follows=True)
    assert not [f for f in _files(path) if "shared" in f]
    save(path, SECOND)
    assert served(path, token) == SECOND
    share(path, relic, content=SECOND)
    save(path, FIRST)
    assert served(path, token) == SECOND


def test_a_link_whose_token_cannot_be_read_is_replaced(path, relic):
    made, token = share(path, relic)
    with db.get_db(path) as conn:
        conn.execute("UPDATE secrets SET encrypted_value = 'x' WHERE service = 'relic_share'")
    again, other = share(path, relic)
    assert other != token and served(path, token) is None and served(path, other) == FIRST
    # Visitors' browsers keep their entries under it.
    assert again.id == made.id
    assert len(_rows(path)) == len(_secrets(path)) == 1


def test_only_the_owner_can_share_and_only_what_is_there(path, relic):
    for user, relic_id in (("bob", relic.id), ("alice", "0123456789abcdef")):
        with pytest.raises(store.RelicError) as refused, db.get_db(path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            store.share(conn, path, user, relic_id, digest=relic.digest, follows=False, days=30, via="web",
                        readers=(), by_link=True, together=False)
        assert refused.value.reason == "not_found"
    (store.relics_dir(path) / f"{relic.id}.html").unlink()
    with pytest.raises(store.RelicError) as refused:
        share(path, relic)
    assert refused.value.reason == "missing"
    assert _nothing_left(path)


def test_a_share_is_made_inside_the_callers_transaction(path, relic):
    with db.get_db(path) as conn, pytest.raises(ValueError):
        store.share(conn, path, "alice", relic.id, digest=relic.digest, follows=False, days=30, via="web",
                    readers=(), by_link=True, together=False)


# --- the audience --------------------------------------------------------------


def _refused(path, relic, **choices):
    with pytest.raises(store.RelicError) as refused:
        share(path, relic, **choices)
    return refused.value.reason


def test_the_audience_is_kept_as_it_was_given(path, relic):
    made, token = share(path, relic, readers=(FAMILY, BOB, BOB), by_link=False, together=True)
    assert token is None
    assert (made.by_link, made.together, set(made.readers), len(made.readers)) == (False, True, {BOB, FAMILY}, 2)
    assert store.share_of(path, "alice", relic.id) == made
    # The whole audience is sent each time, so the last one holds.
    again, token = share(path, relic, readers=(FAMILY,))
    assert (again.id, again.by_link, again.together, again.readers) == (made.id, True, False, (FAMILY,))
    assert store.share_for_token(path, token) == again


def test_a_share_needs_an_audience_of_a_sane_size(path, relic):
    assert _refused(path, relic, by_link=False) == "no_audience"
    many = tuple(store.Reader("user", f"user{n}") for n in range(store.MAX_READERS + 1))
    assert _refused(path, relic, readers=many) == "too_many_readers"
    assert _nothing_left(path)
    made, _token = share(path, relic, readers=many[1:] + many[1:], by_link=False)
    assert len(made.readers) == store.MAX_READERS


def test_entries_are_used_together_only_by_readers(path, relic):
    made, _token = share(path, relic, together=True)
    assert made.together is False


def test_turning_the_link_off_ends_its_address_for_good(path, relic):
    made, token = share(path, relic, readers=(BOB,))
    before = _rows(path)[0]
    held, none = share(path, relic, readers=(BOB,), by_link=False)
    assert (held.id, none) == (made.id, None)
    assert served(path, token) is None and store.share_for_frame(path, store.frame_key(token)) is None
    assert store.share_token(path, held) is None and _secrets(path) == []
    assert store.share_tokens(path, "alice") == {}
    row = _rows(path)[0]
    assert row["token_hash"] != before["token_hash"] and row["frame_hash"] != before["frame_hash"]
    # Saving the same choice again leaves the row's random values alone.
    share(path, relic, readers=(BOB,), by_link=False)
    assert _rows(path)[0]["token_hash"] == row["token_hash"]

    again, other = share(path, relic, readers=(BOB,))
    assert again.id == made.id and other != token
    assert served(path, token) is None and served(path, other) == FIRST
    assert store.share_for_frame(path, store.frame_key(other)) == again
    assert store.share_tokens(path, "alice") == {made.id: other}


def test_a_share_with_the_link_off_opens_nothing_even_for_its_own_digests(path, relic):
    """The digests and the switch each hold by themselves."""
    _made, token = share(path, relic, readers=(BOB,))
    with db.get_db(path) as conn:
        conn.execute("UPDATE relic_shares SET by_link = 0")
    assert store.share_for_token(path, token) is None
    assert store.share_for_frame(path, store.frame_key(token)) is None
    assert store.share_tokens(path, "alice") == {}
    store.reconcile(path)
    assert _secrets(path) == []


def test_a_share_with_people_needs_no_master_key(path, relic, monkeypatch):
    monkeypatch.delenv("ISTOTA_SECRET_KEY")
    made, token = share(path, relic, readers=(BOB,), by_link=False)
    assert token is None and store.shared_document(path, made) == FIRST
    assert _refused(path, relic, readers=(BOB,)) == "no_key"
    assert store.share_of(path, "alice", relic.id) == made


def test_changing_the_audience_leaves_the_version(path, relic):
    made, token = share(path, relic)
    save(path, SECOND, title="Trip with the hotel bill")
    again, same = share(path, relic, content=FIRST, readers=(BOB,), days=None)
    assert (again.id, same, again.digest, again.title) == (made.id, token, relic.digest, "Trip")
    assert (again.expires_at, again.readers) == (None, (BOB,))
    assert served(path, token) == FIRST
    # The live file can be gone, which is nothing to those who get the copy.
    (store.relics_dir(path) / f"{relic.id}.html").unlink()
    share(path, relic, content=FIRST)
    assert served(path, token) == FIRST
    save(path, SECOND, title="Trip 2")
    moved, same = share(path, relic, content=SECOND, readers=(BOB,))
    assert (moved.id, same, moved.title) == (made.id, token, "Trip 2")
    assert served(path, token) == SECOND


def test_the_version_already_shared_does_not_stand_for_later_ones(path, relic):
    share(path, relic)
    save(path, SECOND)
    assert _refused(path, relic, content=FIRST, follows=True) == "changed"
    share(path, relic, content=SECOND, follows=True)
    save(path, FIRST)
    # Its row has the digest it was shared at, and it serves no such copy.
    assert _refused(path, relic, content=SECOND) == "changed"


@pytest.mark.parametrize("harm", ["missing", "altered"])
def test_an_audience_is_not_changed_over_a_lost_copy(path, relic, harm):
    share(path, relic)
    save(path, SECOND)
    [copy] = [store.relics_dir(path) / f for f in _files(path) if "shared" in f]
    copy.unlink() if harm == "missing" else copy.write_bytes(SECOND)
    assert _refused(path, relic, content=FIRST, readers=(BOB,)) == "changed"
    assert _reader_rows(path) == []


def test_taking_readers_out(path, relic):
    share(path, relic, readers=(BOB, FAMILY), by_link=False, together=True)

    def take_out(*readers):
        with db.get_db(path) as conn:
            return store.remove_readers(conn, relic.id, readers)

    assert take_out(store.Reader("group", "bob"), store.Reader("user", "family")) == 0
    assert take_out(BOB) == 1
    assert store.share_of(path, "alice", relic.id).readers == (FAMILY,)
    assert take_out(BOB, FAMILY) == 1
    store.drop_old_copies(path, relic.id)
    assert _nothing_left(path)


def test_a_link_outlives_its_last_reader_and_the_shared_entries_do_not(path, relic):
    """A reader added later must not find the entries open by an old choice."""
    _made, token = share(path, relic, readers=(BOB,), together=True)
    with db.get_db(path) as conn:
        store.remove_readers(conn, relic.id, (BOB,))
    held = store.share_of(path, "alice", relic.id)
    assert (held.readers, held.together) == ((), False)
    assert served(path, token) == FIRST


def test_a_share_from_before_there_were_readers_opens_as_it_did(path, relic):
    made, token = share(path, relic)
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE relic_share_readers")
        for column in ("by_link", "together"):
            conn.execute(f"ALTER TABLE relic_shares DROP COLUMN {column}")
    db.init_db(path)
    assert store.share_for_token(path, token) == made
    assert (made.by_link, made.together, made.readers) == (True, False, ())
    assert store.share_for_frame(path, store.frame_key(token)) == made
    assert served(path, token) == FIRST and store.share_token(path, made) == token
    store.reconcile(path)
    assert served(path, token) == FIRST


# --- how long ------------------------------------------------------------------


@pytest.mark.parametrize("days", [7, 30])
def test_a_share_ends_when_it_was_said_to(path, relic, days):
    made, token = share(path, relic, days=days)
    [row] = _rows(path, "SELECT julianday(expires_at) - julianday('now') AS left FROM relic_shares")
    assert abs(row["left"] - days) < 0.01
    assert served(path, token) == FIRST
    _expire(path)
    assert served(path, token) is None
    assert store.share_for_frame(path, store.frame_key(token)) is None
    assert store.share_of(path, "alice", relic.id) is None


def _expire(path):
    with db.get_db(path) as conn:
        conn.execute("UPDATE relic_shares SET expires_at = datetime('now', '-1 second')")


def test_only_the_offered_lengths_are_taken(path, relic):
    for days in (0, -1, 31, True, "7", 7.0):
        with pytest.raises(ValueError):
            share(path, relic, days=days)
    assert _nothing_left(path)


def test_sharing_after_the_end_makes_a_new_link(path, relic):
    made, token = share(path, relic)
    _expire(path)
    again, other = share(path, relic)
    assert other != token and again.id != made.id
    assert served(path, token) is None and served(path, other) == FIRST
    assert len(_rows(path)) == len(_secrets(path)) == 1


# --- everything that ends one ----------------------------------------------------


def test_stopping_ends_the_link_for_good(path, relic):
    _made, token = share(path, relic)
    assert store.unshare(path, "bob", relic.id) is False
    assert served(path, token) == FIRST
    assert store.unshare(path, "alice", relic.id) is True
    assert served(path, token) is None and _nothing_left(path)
    assert store.unshare(path, "alice", relic.id) is False
    _again, other = share(path, relic)
    assert other != token and served(path, token) is None


def test_stopping_leaves_the_relic_and_other_shares(path, relic):
    other = save(path, FIRST, slug="other")
    _made, kept = share(path, other)
    share(path, relic)
    store.unshare(path, "alice", relic.id)
    assert served(path, kept) == FIRST
    assert store.read_document(path, relic.id) == FIRST


@pytest.mark.parametrize("follows", [False, True])
def test_removing_the_relic_takes_the_share_with_it(path, relic, follows):
    _made, token = share(path, relic, follows=follows, readers=(BOB, FAMILY))
    assert store.remove(path, "bob", relic.id) is False
    assert served(path, token) == FIRST
    assert store.remove(path, "alice", relic.id) is True
    assert served(path, token) is None
    assert _nothing_left(path) and _files(path) == []


def test_the_hourly_upkeep_clears_an_ended_share(path, relic):
    kept_relic = save(path, FIRST, slug="other")
    _made, kept = share(path, kept_relic, readers=(FAMILY,))
    share(path, relic, readers=(BOB,))
    with db.get_db(path) as conn:
        conn.execute("UPDATE relic_shares SET expires_at = datetime('now', '-1 second') WHERE relic_id = ?",
                     (relic.id,))
    store.reconcile(path)
    assert [row["relic_id"] for row in _rows(path)] == [kept_relic.id]
    assert len(_secrets(path)) == 1
    assert _reader_rows(path) == [("group", "family")]
    assert len([f for f in _files(path) if "shared" in f]) == 1
    assert served(path, kept) == FIRST


def test_the_hourly_upkeep_ends_a_share_that_reaches_nobody(path, relic):
    other = save(path, FIRST, slug="other")
    share(path, other, readers=(FAMILY,), by_link=False)
    share(path, relic, readers=(BOB,), by_link=False)
    with db.get_db(path) as conn:
        conn.execute("DELETE FROM relic_share_readers WHERE name = 'bob'")
        conn.execute("INSERT INTO relic_share_readers (share_id, kind, name) VALUES ('fedcba9876543210', 'user', 'bob')")
    store.reconcile(path)
    assert [row["relic_id"] for row in _rows(path)] == [other.id]
    assert _reader_rows(path) == [("group", "family")]
    assert len([f for f in _files(path) if "shared" in f]) == 1


def test_the_hourly_upkeep_clears_what_a_restore_left(path, relic):
    share(path, relic, readers=(BOB,))
    with db.get_db(path) as conn:
        conn.execute("DELETE FROM relics")
        credentials.set_secret(None, "bob", "relic_share", "fedcba9876543210", "stray", connection=conn)
        credentials.set_secret(None, "bob", "karakeep", "api_key", "kept", connection=conn)
    _age_files(path)
    store.reconcile(path)
    assert _nothing_left(path) and _files(path) == []
    assert credentials.get_secret(path, "bob", "karakeep", "api_key") == "kept"


def test_a_copy_being_made_is_not_taken_for_a_stray(path, relic):
    name = f"{relic.id}.{hashlib.sha256(SECOND).hexdigest()}.shared.html"
    (store.relics_dir(path) / name).write_bytes(SECOND)
    store.reconcile(path)
    assert name in _files(path)


def test_removing_the_user_ends_their_shares(config, path, relic):
    _made, token = share(path, relic)
    mine = save(path, FIRST, user="bob", slug="bobs")
    _theirs, kept = share(path, mine)
    report = removal_archive.remove_user(config, "alice")
    assert report.complete, report.problems
    assert served(path, token) is None
    assert [row["user_id"] for row in _rows(path)] == ["bob"]
    assert [row["user_id"] for row in _secrets(path)] == ["bob"]
    assert not [f for f in _files(path) if f.startswith(relic.id)]
    assert served(path, kept) == FIRST
    # The archive holds the relic, not a way in to it.
    archived = b"".join(p.read_bytes() for p in report.archive.rglob("*") if p.is_file())
    assert b"trip.html" in archived
    assert hash_token(token).encode() not in archived and token.encode() not in archived


def test_a_disabled_account_s_link_opens_nothing(path, relic, monkeypatch):
    _made, token = share(path, relic)
    monkeypatch.setattr(store, "current_epoch", lambda conn, user_id: None)
    assert store.share_for_token(path, token) is None
    assert store.share_for_frame(path, store.frame_key(token)) is None


def test_signing_out_everywhere_leaves_a_share_alone(path, relic):
    """A share is for other people, who have no session to end."""
    _made, token = share(path, relic)
    with db.get_db(path) as conn:
        auth.retire_sessions_in(conn, "alice")
    assert served(path, token) == FIRST


# --- what the owner is told --------------------------------------------------------


def test_the_owner_s_shares_are_listed_with_what_they_show(path, relic):
    assert store.share_of(path, "alice", relic.id) is None
    made, _token = share(path, relic, via="link")
    held = store.share_of(path, "alice", relic.id)
    assert held == made
    assert (held.relic_id, held.user_id, held.follows, held.digest) == (relic.id, "alice", False, relic.digest)
    assert store.share_of(path, "bob", relic.id) is None
    assert store.share_of(path, "alice", "0123456789abcdef") is None
    [row] = _rows(path)
    assert row["created_via"] == "link"


def test_nothing_a_visitor_asks_writes_to_the_database(path, relic):
    _made, token = share(path, relic)
    with db.get_db(path) as conn:
        before = conn.execute("PRAGMA data_version").fetchone()[0]
        for value in (token, "x" * 43):
            store.share_for_token(path, value)
            store.share_for_frame(path, store.frame_key(value))
        served(path, token)
        assert conn.execute("PRAGMA data_version").fetchone()[0] == before
    # The control: a write by anybody else does move it.
    with db.get_db(path) as conn:
        before = conn.execute("PRAGMA data_version").fetchone()[0]
        save(path, SECOND)
        assert conn.execute("PRAGMA data_version").fetchone()[0] != before


# --- not a credential --------------------------------------------------------------


def test_the_token_is_no_credential_of_the_user_s(config, path, relic):
    """A task can be granted, list, export or use what the vault holds, and this is not in it."""
    from istota.credentials import local, names, schema
    from istota.credentials.broker import bindings, grants
    from istota.credentials.kdbx_export import ExportOptions, build_kdbx
    from istota.sandbox import task_env
    from istota.settings_plan import secrets as plan_secrets

    # With one user the credentials of tasks are on without a sandbox.
    config.users.pop("bob")
    made, token = share(path, relic)
    held = credentials.list_user_services(path, "alice")
    assert [entry["key"] for entry in held["relic_share"]] == [made.id]
    assert "relic_share" not in schema.all_known_services({}) and "relic_share" not in schema.known_service_keys({})
    assert not schema.service_accepts_key("relic_share", made.id)
    assert "relic_share" not in plan_secrets.provisionable_keys({})
    assert not names.has_shared_credentials(path, "alice")
    assert task_env._vault_credentials(config, "alice") == {}
    with pytest.raises(ValueError, match="export_empty"):
        build_kdbx(path, "alice", password="a long export password", keyfile=None, options=ExportOptions(8192, 1, 1))
    with db.get_db(path) as conn:
        assert bindings.credential_groups(conn, "alice") == {}
        assert not local.is_local(conn, "alice", made.id)
        assert plan_secrets.snapshot_secrets(conn, "alice", []) == []
        grants.grant_what_exists(conn, "alice")
        assert grants.get_grant(conn, "alice", made.id) is None
    # The control: what is stored as a credential is one.
    with db.get_db(path) as conn:
        credentials.set_secret(None, "alice", "vault_entries", "site", token, connection=conn)
    assert names.has_shared_credentials(path, "alice")
    assert task_env._vault_credentials(config, "alice") == {"site": token}
