"""Pairing codes become ordinary approved handoffs, on the real DB and credential authority."""

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import secrets
from threading import Barrier

import pytest

from istota import db, user_profiles
from istota.config import Config, UserConfig, WebConfig
from istota.webui import auth, mobile_auth as mobile


@pytest.fixture
def config(db_path):
    user_profiles.ensure_profile(db_path, "alice")
    user_profiles.ensure_profile(db_path, "bob")
    return Config(db_path=db_path, users={"alice": UserConfig(), "bob": UserConfig()},
                  web=WebConfig(auth=["email", "nextcloud", "local_code"]))


@pytest.fixture
def identity(config):
    return auth.upsert_identity(config.db_path, "alice", "alice@example.com")


def mint(config, identity, user_id="alice"):
    return mobile.create_pairing(config, user_id=user_id, method="email", epoch=identity.credential_epoch)


def proofs():
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge, secrets.token_urlsafe(32)


def redeem(config, code, source="192.0.2.1"):
    verifier, challenge, state = proofs()
    approval = mobile.redeem_pairing(config, pairing=code, challenge=challenge, state=state, source=source)
    return approval, verifier, state


def text_values(config):
    values = []
    with db.get_db(config.db_path) as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for table in tables:
            for row in conn.execute(f'SELECT * FROM "{table}"'):
                values.extend(v for v in tuple(row) if isinstance(v, str))
    return values


def test_mint_redeem_exchange_returns_the_minting_credential(config, identity):
    pairing = mint(config, identity)
    assert mobile._valid_proof(pairing.code)
    approval, verifier, state = redeem(config, pairing.code)
    assert approval.state == state
    credential = mobile.redeem_request(config, approval.request_id, code=approval.code, verifier=verifier)
    assert (credential.user_id, credential.method, credential.epoch) == ("alice", "email", identity.credential_epoch)
    with pytest.raises(mobile.HandoffError, match="replay"):
        mobile.redeem_request(config, approval.request_id, code=approval.code, verifier=verifier)


def test_no_raw_code_is_stored(config, identity):
    pairing = mint(config, identity)
    assert not any(pairing.code in value for value in text_values(config))
    approval, verifier, _ = redeem(config, pairing.code)
    stored = text_values(config)
    for secret in (pairing.code, approval.code, verifier):
        assert not any(secret in value for value in stored)
    with db.get_db(config.db_path) as conn:
        row = conn.execute("SELECT code_digest, request_id, redeemed_at FROM web_mobile_pairings").fetchone()
    assert row["code_digest"] == hashlib.sha256(pairing.code.encode()).hexdigest()
    assert row["request_id"] == approval.request_id and row["redeemed_at"]


def test_unknown_code_is_invalid(config, identity):
    mint(config, identity)
    with pytest.raises(mobile.HandoffError, match="invalid"):
        redeem(config, secrets.token_urlsafe(32))


def test_expired_code_is_expired(config, identity):
    pairing = mint(config, identity)
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE web_mobile_pairings SET expires_at=?", (auth._timestamp(-1),))
    with pytest.raises(mobile.HandoffError, match="expired"):
        redeem(config, pairing.code)


def test_cancelled_code_is_expired(config, identity):
    pairing = mint(config, identity)
    assert mobile.cancel_pairing(config.db_path, "alice", pairing.id) is True
    assert mobile.cancel_pairing(config.db_path, "alice", pairing.id) is False
    with pytest.raises(mobile.HandoffError, match="expired"):
        redeem(config, pairing.code)


def test_redeemed_code_is_replay_and_cannot_be_cancelled(config, identity):
    pairing = mint(config, identity)
    redeem(config, pairing.code)
    with pytest.raises(mobile.HandoffError, match="replay"):
        redeem(config, pairing.code)
    assert mobile.cancel_pairing(config.db_path, "alice", pairing.id) is False


def test_cancel_is_scoped_to_the_owner(config, identity):
    pairing = mint(config, identity)
    assert mobile.cancel_pairing(config.db_path, "bob", pairing.id) is False
    assert mobile.pairing_status(config.db_path, "alice", pairing.id) == "pending"


@pytest.mark.parametrize("change", ["password", "epoch", "disabled", "method"])
def test_credential_change_between_mint_and_redeem_refuses(config, identity, change):
    pairing = mint(config, identity)
    if change == "password":
        auth.set_password(config.db_path, "alice", "a new password for alice")
    elif change == "epoch":
        auth.bump_epoch(config.db_path, "alice")
    elif change == "disabled":
        auth.set_disabled(config.db_path, "alice", True)
    else:
        config.web.auth = ["nextcloud"]
    with pytest.raises(mobile.HandoffError, match="invalid"):
        redeem(config, pairing.code)
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM web_mobile_auth_requests").fetchone()[0] == 0
        assert conn.execute("SELECT redeemed_at FROM web_mobile_pairings").fetchone()[0] is None


def test_mint_validates_the_session_credential(config, identity):
    with pytest.raises(mobile.HandoffError, match="invalid"):
        mobile.create_pairing(config, user_id="alice", method="email", epoch=identity.credential_epoch + 1)
    with pytest.raises(mobile.HandoffError, match="invalid"):
        mobile.create_pairing(config, user_id="carol", method="nextcloud", epoch=0)


def test_live_cap_per_user(config, identity):
    pairings = [mint(config, identity) for _ in range(mobile.MAX_LIVE_PAIRINGS)]
    with pytest.raises(mobile.HandoffError, match="throttled"):
        mint(config, identity)
    # Another user's slots are their own.
    assert mobile.create_pairing(config, user_id="bob", method="nextcloud", epoch=0).id
    # Cancelled, redeemed and expired codes free their slots.
    mobile.cancel_pairing(config.db_path, "alice", pairings[0].id)
    redeem(config, pairings[1].code)
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE web_mobile_pairings SET expires_at=? WHERE id=?", (auth._timestamp(-1), pairings[2].id))
    for _ in range(mobile.MAX_LIVE_PAIRINGS):
        mint(config, identity)
    with pytest.raises(mobile.HandoffError, match="throttled"):
        mint(config, identity)


def test_per_source_attempts_count_failures(config, identity):
    for _ in range(mobile.MAX_PAIR_ATTEMPTS):
        with pytest.raises(mobile.HandoffError, match="invalid"):
            redeem(config, secrets.token_urlsafe(32))
    pairing = mint(config, identity)
    with pytest.raises(mobile.HandoffError, match="throttled"):
        redeem(config, pairing.code)
    # The throttled attempt did not spend the code; another source still can.
    assert redeem(config, pairing.code, source="192.0.2.9")[0].request_id
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM web_auth_attempts WHERE kind='mobile_pair'").fetchone()[0] == 11


def test_attempt_kinds_do_not_mix(config, identity):
    for _ in range(mobile.MAX_PAIR_ATTEMPTS):
        with pytest.raises(mobile.HandoffError, match="invalid"):
            redeem(config, secrets.token_urlsafe(32))
    _, challenge, state = proofs()
    assert mobile.create_request(config.db_path, challenge=challenge, state=state, source="192.0.2.1").request_id
    with db.get_db(config.db_path) as conn:
        conn.execute("DELETE FROM web_auth_attempts")
        conn.execute("DELETE FROM web_mobile_auth_requests")
        conn.executemany("INSERT INTO web_auth_attempts(kind,key,at) VALUES('mobile_create',?,?)",
                         [(hashlib.sha256(b"192.0.2.1").hexdigest(), auth._timestamp())] * mobile.MAX_CREATIONS)
    pairing = mint(config, identity)
    assert redeem(config, pairing.code)[0].request_id


def test_pair_admission_shares_the_pending_bound(config, identity):
    for _ in range(mobile.MAX_PENDING):
        _, challenge, state = proofs()
        mobile.create_request(config.db_path, challenge=challenge, state=state, source="192.0.2.1")
    pairing = mint(config, identity)
    with pytest.raises(mobile.HandoffError, match="throttled"):
        redeem(config, pairing.code)


@pytest.mark.parametrize("field", ["pairing", "challenge", "state"])
@pytest.mark.parametrize("bad", [None, 3, "", "x" * 42, "!" * 43, "x" * 44])
def test_redeem_refuses_malformed_proofs_before_the_database(config, field, bad):
    values = dict(pairing=secrets.token_urlsafe(32), challenge=secrets.token_urlsafe(32),
                  state=secrets.token_urlsafe(32), source="192.0.2.1")
    values[field] = bad
    with pytest.raises(mobile.HandoffError, match="invalid"):
        mobile.redeem_pairing(config, **values)
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM web_auth_attempts").fetchone()[0] == 0


def test_concurrent_redemption_is_once_only(config, identity):
    pairing = mint(config, identity)
    barrier = Barrier(2)

    def attempt(_):
        barrier.wait()
        try:
            redeem(config, pairing.code)
            return "ok"
        except mobile.HandoffError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert sorted(results) == ["ok", "replay"]
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM web_mobile_auth_requests").fetchone()[0] == 1


def test_status_through_every_state(config, identity):
    status = lambda p: mobile.pairing_status(config.db_path, "alice", p.id)  # noqa: E731
    pairing = mint(config, identity)
    assert status(pairing) == "pending"
    approval, verifier, _ = redeem(config, pairing.code)
    assert status(pairing) == "signing_in"
    mobile.redeem_request(config, approval.request_id, code=approval.code, verifier=verifier)
    assert status(pairing) == "connected"

    cancelled = mint(config, identity)
    mobile.cancel_pairing(config.db_path, "alice", cancelled.id)
    assert status(cancelled) == "cancelled"

    lapsed = mint(config, identity)
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE web_mobile_pairings SET expires_at=? WHERE id=?", (auth._timestamp(-1), lapsed.id))
    assert status(lapsed) == "expired"


def test_status_is_expired_when_the_linked_request_lapses_or_is_pruned(config, identity):
    status = lambda p: mobile.pairing_status(config.db_path, "alice", p.id)  # noqa: E731
    pairing = mint(config, identity)
    approval, _, _ = redeem(config, pairing.code)
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE web_mobile_auth_requests SET expires_at=?", (auth._timestamp(-1),))
    assert status(pairing) == "expired"
    mobile.prune_requests(config.db_path)
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM web_mobile_auth_requests").fetchone()[0] == 0
    assert status(pairing) == "expired"


def test_status_is_expired_once_the_handoff_code_can_no_longer_be_exchanged(config, identity):
    pairing = mint(config, identity)
    redeem(config, pairing.code)
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE web_mobile_auth_requests SET code_expires_at=?", (auth._timestamp(-1),))
    assert mobile.pairing_status(config.db_path, "alice", pairing.id) == "expired"


def test_status_refuses_unknown_and_foreign_ids(config, identity):
    pairing = mint(config, identity)
    for user_id, pairing_id in (("bob", pairing.id), ("alice", pairing.id + 1000), ("alice", "1")):
        with pytest.raises(mobile.HandoffError, match="invalid"):
            mobile.pairing_status(config.db_path, user_id, pairing_id)


def test_prune_removes_old_pairings_and_attempts_and_keeps_live_ones(config, identity):
    live = mint(config, identity)
    recent = mint(config, identity)
    old = mint(config, identity)
    with pytest.raises(mobile.HandoffError, match="invalid"):
        redeem(config, secrets.token_urlsafe(32))
    with db.get_db(config.db_path) as conn:
        # Past expiry but inside the status window: still readable.
        conn.execute("UPDATE web_mobile_pairings SET expires_at=? WHERE id=?", (auth._timestamp(-60), recent.id))
        conn.execute("UPDATE web_mobile_pairings SET expires_at=? WHERE id=?",
                     (auth._timestamp(-mobile.REQUEST_TTL_SECONDS - 1), old.id))
        conn.execute("UPDATE web_auth_attempts SET at=?", (auth._timestamp(-mobile.REQUEST_TTL_SECONDS - 1),))
    mobile.prune_requests(config.db_path)
    with db.get_db(config.db_path) as conn:
        ids = {r[0] for r in conn.execute("SELECT id FROM web_mobile_pairings")}
        assert conn.execute("SELECT count(*) FROM web_auth_attempts WHERE kind='mobile_pair'").fetchone()[0] == 0
    assert ids == {live.id, recent.id}
    assert mobile.pairing_status(config.db_path, "alice", recent.id) == "expired"


def test_mint_prunes(config, identity):
    old = mint(config, identity)
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE web_mobile_pairings SET expires_at=?", (auth._timestamp(-mobile.REQUEST_TTL_SECONDS - 1),))
    new = mint(config, identity)
    with db.get_db(config.db_path) as conn:
        digests = [r[0] for r in conn.execute("SELECT code_digest FROM web_mobile_pairings")]
    assert digests == [hashlib.sha256(new.code.encode()).hexdigest()]
    assert old.code != new.code
