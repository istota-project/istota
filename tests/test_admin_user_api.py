"""The admin user settings editor's API: GET, PATCH, the WhatsApp reset and the
login-email PUT, through the authenticated HTTP seam."""

import base64
import json
import logging

from httpx import ASGITransport, AsyncClient
from itsdangerous import TimestampSigner
import pytest

from istota import db, user_profiles
from istota.config import Config, SiteConfig, WebConfig
from istota.webui import auth as web_auth
from tests.support import web_sign_in

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

URL = "/istota/api/admin/users"
PASSWORD = "a long example passphrase"


@pytest.fixture
def configured(db_path, monkeypatch):
    from istota.webui import app as mod

    config = Config(db_path=db_path, site=SiteConfig(hostname="example.com"),
                    web=WebConfig(auth=["email", "nextcloud"]), admin_users={"alice"})
    config.sms.enabled = True
    config.whatsapp.enabled = True
    monkeypatch.setattr(mod, "_config", config)
    monkeypatch.setattr(mod.app.state, "istota_config", config, raising=False)
    for name in ("alice", "bob", "carol"):
        user_profiles.ensure_profile(db_path, name, display_name=name.title())
    web_auth.upsert_identity(db_path, "alice", "alice@example.com")
    web_auth.upsert_identity(db_path, "bob", "bob@example.com")
    monkeypatch.setattr(web_auth, "_N", 1024)
    web_auth.set_password(db_path, "alice", PASSWORD)
    monkeypatch.setattr(mod.web_auth_mail, "send_auth_email", lambda *args: True)
    return mod


@pytest.fixture
def delivered(monkeypatch):
    """Every send, from the web process or from the daemon's hand-off pass."""
    from istota.notifications import delivery

    calls = []
    monkeypatch.setattr(delivery, "send_notification",
                        lambda config, user_id, message, **kw: calls.append(user_id) or True)
    return calls


def _hand_offs(configured):
    with db.get_db(configured._config.db_path) as conn:
        return conn.execute("SELECT key FROM shared_kv WHERE namespace = '_notification_delivery'").fetchall()


def session(client, mod, username):
    identity = web_auth.get_identity(mod._config.db_path, username)
    data = {"user": {"username": username, "display_name": username.title()},
            "session_id": "fixture-session",
            "auth": {"method": "nextcloud", "epoch": identity.credential_epoch if identity else 0}}
    secret = mod._session_secret
    value = TimestampSigner(str(secret)).sign(base64.b64encode(json.dumps(data).encode())).decode()
    client.cookies.set("istota_session", value, domain="example.com", path="/istota/")


@pytest.fixture
async def client(configured):
    async with AsyncClient(transport=ASGITransport(app=configured.app), base_url="https://example.com",
                           headers={"origin": "https://example.com"}) as client:
        session(client, configured, "alice")
        yield client


async def put_identity(client, user_id, body):
    """The login-email PUT, confirmed with the admin's own password."""
    proof = await web_sign_in.step_up(client, "admin_identity_change", PASSWORD)
    return await client.put(f"{URL}/{user_id}/identity", json={**body, "step_up": proof})


def _profile(configured, user_id):
    return user_profiles.get_profile(configured._config.db_path, user_id)


def _binding(configured, user_id):
    with db.get_db(configured._config.db_path) as conn:
        return db.get_whatsapp_binding(conn, user_id)


def _notifications(configured, user_id=None):
    with db.get_db(configured._config.db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM notifications WHERE source = 'admin_profile_change'"
            + (" AND user_id = ?" if user_id else ""),
            (user_id,) if user_id else (),
        ).fetchall()
    return [dict(row) for row in rows]


def _manage(configured, user_id, *fields):
    with db.get_db(configured._config.db_path) as conn:
        user_profiles.set_managed_fields(conn, user_id, fields)


WRITES = [("PATCH", "/bob"), ("POST", "/bob/whatsapp/reset"), ("PUT", "/bob/identity")]


@pytest.mark.parametrize("method,path", [("GET", "/bob"), *WRITES])
async def test_non_admin_refused(client, configured, method, path):
    session(client, configured, "bob")
    response = await client.request(method, URL + path, json={})
    assert response.status_code == 403


@pytest.mark.parametrize("method,path", WRITES)
async def test_writes_require_origin(client, method, path):
    response = await client.request(method, URL + path, json={}, headers={"origin": ""})
    assert response.status_code == 403


class TestCorrespondentScopes:
    async def test_the_options_offer_web_and_scopes_and_nothing_refused(self, client):
        options = (await client.get(URL + "/bob")).json()["options"]
        offered = options["correspondent_scopes"]
        assert "web" in offered and "calendar" in offered
        assert not set(offered) & set(user_profiles.CORRESPONDENT_REFUSED_SCOPES)
        assert "recall" not in offered
        # Already kept on every such turn, so not a choice.
        assert not set(offered) & set(options["correspondent_default_scopes"])
        assert "email" in options["correspondent_default_scopes"]

    async def test_web_is_offered_when_the_skill_index_cannot_be_read(self, client, monkeypatch):
        def unreadable(*args, **kwargs):
            raise OSError("no skills")

        monkeypatch.setattr("istota.skills._loader.load_skill_index", unreadable)
        options = (await client.get(URL + "/bob")).json()["options"]
        assert options["correspondent_scopes"] == ["web"]

    async def test_an_admin_write_reaches_what_a_turn_reads(self, client, configured):
        from istota.rooms import scopes
        from istota.skills._loader import load_skill_index

        response = await client.patch(
            URL + "/bob", json={"correspondent_scopes": ["calendar", "web"]},
        )
        assert response.status_code == 200
        assert response.json()["profile"]["correspondent_scopes"] == ["calendar", "web"]
        config = configured._config
        index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
        with db.get_db(config.db_path) as conn:
            allowance = scopes.correspondent_scopes(conn, "bob", skill_index=index)
        assert "calendar" in allowance.scopes and allowance.web is True

    async def test_an_empty_list_clears_it(self, client, configured):
        user_profiles.update_profile(configured._config.db_path, "bob",
                                     correspondent_scopes=["calendar"])
        response = await client.patch(URL + "/bob", json={"correspondent_scopes": []})
        assert response.status_code == 200
        assert _profile(configured, "bob").correspondent_scopes == []

    @pytest.mark.parametrize("name", user_profiles.CORRESPONDENT_REFUSED_SCOPES)
    async def test_a_refused_name_is_a_field_refusal_and_writes_nothing(
        self, client, configured, name,
    ):
        response = await client.patch(URL + "/bob", json={
            "display_name": "Robert", "correspondent_scopes": ["calendar", name],
        })
        assert response.status_code == 400
        body = response.json()
        assert body["error"] == "invalid_field"
        assert body["fields"] == ["correspondent_scopes"]
        assert name in body["detail"]
        profile = _profile(configured, "bob")
        assert profile.correspondent_scopes == []
        assert profile.display_name == "Bob"

    @pytest.mark.parametrize("value", ["calendar", [1], {"calendar": True}])
    async def test_a_malformed_value_is_a_field_refusal(self, client, value):
        response = await client.patch(URL + "/bob", json={"correspondent_scopes": value})
        assert response.status_code == 400
        assert response.json()["fields"] == ["correspondent_scopes"]

    async def test_a_name_the_index_lacks_is_kept_for_the_reader_to_drop(self, client, configured):
        response = await client.patch(URL + "/bob", json={"correspondent_scopes": ["removed-skill"]})
        assert response.status_code == 200
        assert _profile(configured, "bob").correspondent_scopes == ["removed-skill"]

    async def test_a_non_admin_cannot_write_it_for_anyone(self, client, configured):
        session(client, configured, "bob")
        for target in ("bob", "carol"):
            response = await client.patch(
                f"{URL}/{target}", json={"correspondent_scopes": ["calendar"]},
            )
            assert response.status_code == 403
            assert _profile(configured, target).correspondent_scopes == []

    async def test_a_managed_value_is_refused(self, client, configured):
        _manage(configured, "bob", "correspondent_scopes")
        response = await client.patch(URL + "/bob", json={"correspondent_scopes": ["calendar"]})
        assert response.status_code == 409
        assert response.json()["fields"] == ["correspondent_scopes"]
        assert _profile(configured, "bob").correspondent_scopes == []


class TestAnswersTo:
    @pytest.fixture(autouse=True)
    def _users(self, configured):
        from istota.config import UserConfig

        configured._config.users = {name: UserConfig() for name in ("alice", "bob", "carol")}

    async def test_a_group_and_its_room(self, client, configured):
        from istota.groups import service
        from istota.groups.rooms import create_group_room

        with db.get_db(configured._config.db_path) as conn:
            service.create_group(conn, configured._config, "support", actor_id="alice", is_admin=True,
                                 expected_revision=0, owners=["carol"], display_name="Support")
            token = create_group_room(conn, "carol", "support", "Intake", "request-0001")["room"].token
        options = (await client.get(URL + "/bob")).json()["options"]
        assert options["answers_to"] == {
            "users": [{"user_id": "alice", "display_name": "Alice"}, {"user_id": "carol", "display_name": "Carol"}],
            "groups": [{"group_id": "support", "display_name": "Support",
                        "rooms": [{"token": token, "name": "Intake"}]}],
        }
        assert options["confirmation_timeout_minutes"] == 120
        body = {"answers_to": "group:support", "answers_to_room": token}
        response = await client.patch(URL + "/bob", json=body)
        assert response.status_code == 200, response.text
        profile = response.json()["profile"]
        assert {name: profile[name] for name in body} == body
        # The room belongs to the group, so one cannot go without the other.
        response = await client.patch(URL + "/bob", json={"answers_to": ""})
        assert response.status_code == 400
        assert response.json()["fields"] == ["answers_to_room"]
        response = await client.patch(URL + "/bob", json={"answers_to": "", "answers_to_room": ""})
        assert response.status_code == 200
        assert _profile(configured, "bob").answers_to == ""

    async def test_the_address_an_accounts_mail_leaves_from(self, client, configured):
        async def own_address():
            return (await client.get(URL + "/bob")).json()["options"]["own_address"]

        email = configured._config.email
        email.enabled, email.bot_email = True, "marvin@bot.example.com"
        email.catchall_domain, email.send_as = True, "header"
        assert await own_address() == {"address": "bob@bot.example.com", "problem": ""}
        email.send_as = "off"
        answer = await own_address()
        assert answer["address"] is None and "send_as is off" in answer["problem"]

        response = await client.patch(URL + "/bob", json={"send_from_own_address": "yes"})
        assert response.status_code == 400
        assert response.json()["fields"] == ["send_from_own_address"]
        # Stored without an effect: `istota doctor` says so, and the setting works once it can.
        response = await client.patch(URL + "/bob", json={"send_from_own_address": True})
        assert response.status_code == 200, response.text
        assert response.json()["profile"]["send_from_own_address"] is True
        session(client, configured, "bob")
        response = await client.put("/istota/api/settings/profile", json={"send_from_own_address": False})
        assert response.status_code == 400
        assert _profile(configured, "bob").send_from_own_address is True

    async def test_the_list_says_who_an_account_answers_to(self, client, configured):
        from istota.groups import service

        async def delegated():
            users = (await client.get(URL)).json()["users"]
            return {user["user_id"]: user["delegated"] for user in users}

        assert set((await delegated()).values()) == {None}
        await client.patch(URL + "/bob", json={"answers_to": "user:carol"})
        assert (await delegated())["bob"] == {"label": "Carol", "problem": ""}
        with db.get_db(configured._config.db_path) as conn:
            service.create_group(conn, configured._config, "support", actor_id="alice", is_admin=True,
                                 expected_revision=0, owners=["carol"], display_name="Support team")
        await client.patch(URL + "/bob", json={"answers_to": "group:support"})
        assert (await delegated())["bob"] == {"label": "Support team", "problem": ""}

        # Nobody is left, and a value stored for an admin's account does nothing.
        web_auth.upsert_identity(configured._config.db_path, "carol", "carol@example.com")
        web_auth.set_disabled(configured._config.db_path, "carol", True)
        with db.get_db(configured._config.db_path) as conn:
            conn.execute("UPDATE user_profiles SET answers_to = 'user:carol' WHERE user_id = 'alice'")
        shown = await delegated()
        assert shown["bob"]["label"] == "Support team"
        assert shown["bob"]["problem"] == "group support, which has no member left who could read them"
        assert shown["alice"] is None

    @pytest.mark.parametrize(("target", "body", "field"), [
        ("bob", {"answers_to": "user:nobody"}, "answers_to"),
        ("bob", {"answers_to": "user:bob"}, "answers_to"),
        ("bob", {"answers_to": ["user:carol"]}, "answers_to"),
        ("bob", {"answers_to": "user:carol", "answers_to_room": "tok"}, "answers_to_room"),
        ("alice", {"answers_to": "user:carol"}, "answers_to"),
    ])
    async def test_a_refusal_names_the_field_and_writes_nothing(self, client, configured, target, body, field):
        response = await client.patch(f"{URL}/{target}", json={"display_name": "Other", **body})
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_field"
        assert response.json()["fields"] == [field]
        assert "answers_to" not in response.json()["detail"] or not isinstance(body["answers_to"], str)
        profile = _profile(configured, target)
        assert (profile.answers_to, profile.display_name) == ("", target.title())

    async def test_the_account_cannot_choose_its_own_keeper(self, client, configured):
        session(client, configured, "bob")
        assert (await client.patch(URL + "/bob", json={"answers_to": "user:carol"})).status_code == 403
        response = await client.put("/istota/api/settings/profile", json={"answers_to": "user:carol"})
        assert response.status_code == 400
        assert _profile(configured, "bob").answers_to == ""


class TestGet:
    async def test_shape(self, client, configured):
        _manage(configured, "bob", "email_addresses")
        user_profiles.update_profile(configured._config.db_path, "bob",
                                     sms_phone_number="+15550100001", log_channel="tok1")
        data = (await client.get(URL + "/bob")).json()
        assert data["user_id"] == "bob"
        assert data["is_admin"] is False
        assert data["identity"]["email"] == "bob@example.com"
        assert data["identity"]["state"] == "passwordless"
        assert set(data["profile"]) == set(user_profiles.ADMIN_EDITABLE_FIELDS)
        assert data["profile"]["sms_phone_number"] == "+15550100001"
        assert data["channels"] == {"log_channel": "tok1", "alerts_channel": ""}
        assert data["managed"] == ["email_addresses"]
        options = data["options"]
        assert options["outbound_approval"] == ["", "off", "outside_threads", "untrusted", "all"]
        assert options["outbound_approval_floor"] == "untrusted"
        assert options["sms_enabled"] is True and options["whatsapp_enabled"] is True
        assert options["skills"] and options["modules"]
        assert "password_hash" not in json.dumps(data)

    async def test_no_identity_and_admin_badge(self, client):
        alice = (await client.get(URL + "/alice")).json()
        carol = (await client.get(URL + "/carol")).json()
        assert alice["is_admin"] is True
        assert carol["identity"] is None

    async def test_missing_profile_is_404(self, client):
        assert (await client.get(URL + "/nobody")).status_code == 404

    async def test_whatsapp_status_unbound(self, client):
        data = (await client.get(URL + "/bob")).json()
        assert data["whatsapp"] == {"number": "", "status": "unbound", "identity": None,
                                    "provider": None, "last_seen_at": None}

    async def test_whatsapp_status_awaiting(self, client, configured):
        with db.get_db(configured._config.db_path) as conn:
            db.set_whatsapp_binding(conn, "bob", bootstrap_phone_number="+15550100002")
        data = (await client.get(URL + "/bob")).json()
        assert data["whatsapp"]["number"] == "+15550100002"
        assert data["whatsapp"]["status"] == "awaiting_first_message"
        assert data["whatsapp"]["identity"] is None

    async def test_whatsapp_status_enrolled_masks_identity(self, client, configured):
        jid = "15550100002@s.whatsapp.net"
        with db.get_db(configured._config.db_path) as conn:
            db.set_whatsapp_binding(conn, "bob", bootstrap_phone_number="+15550100002")
            conn.execute("UPDATE whatsapp_user_bindings SET jid = ?, provider = 'baileys' WHERE user_id = 'bob'", (jid,))
        data = (await client.get(URL + "/bob")).json()
        assert data["whatsapp"]["status"] == "enrolled"
        assert data["whatsapp"]["provider"] == "baileys"
        assert data["whatsapp"]["identity"] == user_profiles.mask_whatsapp_identifier(jid)
        assert jid not in json.dumps(data)

    async def test_whatsapp_status_opted_out_wins(self, client, configured):
        with db.get_db(configured._config.db_path) as conn:
            db.set_whatsapp_binding(conn, "bob", bootstrap_phone_number="+15550100002", bsuid="US.1")
            conn.execute("UPDATE whatsapp_user_bindings SET opted_out_at = '2026-01-01' WHERE user_id = 'bob'")
        data = (await client.get(URL + "/bob")).json()
        assert data["whatsapp"]["status"] == "opted_out"

    async def test_last_login_and_last_seen_are_utc_instants(self, client, configured):
        # Stored naive UTC must reach the browser marked Z, or it is read as local time (#1211).
        with db.get_db(configured._config.db_path) as conn:
            db.set_whatsapp_binding(conn, "bob", bootstrap_phone_number="+15550100002", bsuid="US.1")
            conn.execute("UPDATE whatsapp_user_bindings SET last_seen_at = '2026-12-11 15:00:00' WHERE user_id = 'bob'")
            conn.execute("UPDATE web_auth_identities SET last_login_at = '2026-12-11 15:00:00.123456' "
                         "WHERE user_id = 'bob'")
            conn.commit()
        listed = (await client.get(URL)).json()["users"]
        assert next(u for u in listed if u["user_id"] == "bob")["identity"]["last_login_at"] == "2026-12-11T15:00:00Z"
        data = (await client.get(URL + "/bob")).json()
        assert data["identity"]["last_login_at"] == "2026-12-11T15:00:00Z"
        assert data["whatsapp"]["last_seen_at"] == "2026-12-11T15:00:00Z"


class TestPatch:
    async def test_partial_write_touches_only_given_keys(self, client, configured):
        user_profiles.update_profile(configured._config.db_path, "bob", timezone="Europe/Warsaw",
                                     trusted_email_senders=["*@x.org"])
        response = await client.patch(URL + "/bob", json={"display_name": "Robert", "max_foreground_workers": 3})
        assert response.status_code == 200, response.text
        profile = _profile(configured, "bob")
        assert profile.display_name == "Robert"
        assert profile.max_foreground_workers == 3
        assert profile.timezone == "Europe/Warsaw"
        assert profile.trusted_email_senders == ["*@x.org"]
        assert response.json()["profile"]["display_name"] == "Robert"

    @pytest.mark.parametrize("body", [
        {"log_channel": "x"},
        {"routing": {}},
        {"nonsense": 1},
    ])
    async def test_unknown_or_self_only_key_is_400(self, client, body):
        response = await client.patch(URL + "/bob", json=body)
        assert response.status_code == 400
        assert "unknown field" in response.json()["detail"]

    @pytest.mark.parametrize("field,value", [
        ("sms_phone_number", "555-0100"),
        ("whatsapp_number", "0048123"),
        ("email_addresses", ["not-an-address"]),
        ("outbound_approval", "sometimes"),
        ("max_background_workers", -1),
    ])
    async def test_invalid_value_is_400_naming_the_field(self, client, field, value):
        response = await client.patch(URL + "/bob", json={field: value})
        assert response.status_code == 400
        assert response.json()["fields"] == [field]
        assert isinstance(response.json()["detail"], str)

    async def test_outbound_approval_is_floor_bounded(self, client, configured):
        response = await client.patch(URL + "/bob", json={"outbound_approval": "off"})
        assert response.status_code == 400
        assert "floor" in response.json()["detail"]
        assert (await client.patch(URL + "/bob", json={"outbound_approval": "all"})).status_code == 200
        assert (await client.patch(URL + "/bob", json={"outbound_approval": ""})).status_code == 200

    async def test_a_stored_value_below_the_floor_resubmitted_passes(self, client, configured):
        user_profiles.update_profile(configured._config.db_path, "bob", outbound_approval="off")
        response = await client.patch(URL + "/bob", json={"outbound_approval": "off", "display_name": "B"})
        assert response.status_code == 200

    async def test_managed_change_is_409_and_unchanged_resubmit_passes(self, client, configured):
        user_profiles.update_profile(configured._config.db_path, "bob", email_addresses=["bob@example.com"])
        _manage(configured, "bob", "email_addresses", "whatsapp_number")
        response = await client.patch(URL + "/bob", json={"email_addresses": ["other@example.com"]})
        assert response.status_code == 409
        assert response.json()["fields"] == ["email_addresses"]
        assert response.json()["error"] == "managed_by_provisioning"
        assert (await client.patch(URL + "/bob", json={"whatsapp_number": "+15550100009"})).status_code == 409
        response = await client.patch(URL + "/bob", json={"email_addresses": ["bob@example.com"], "display_name": "B"})
        assert response.status_code == 200
        assert _profile(configured, "bob").display_name == "B"

    async def test_email_held_in_another_users_addresses_is_409_naming_them(self, client, configured):
        user_profiles.update_profile(configured._config.db_path, "carol", email_addresses=["c@example.com"])
        response = await client.patch(URL + "/bob", json={"email_addresses": ["C@example.com"]})
        assert response.status_code == 409
        assert response.json()["fields"] == ["email_addresses"]
        assert "carol" in response.json()["detail"]

    async def test_email_held_as_another_users_login_is_409(self, client):
        response = await client.patch(URL + "/carol", json={"email_addresses": ["bob@example.com"]})
        assert response.status_code == 409
        assert "bob" in response.json()["detail"]

    async def test_duplicate_sms_is_409_naming_the_holder(self, client, configured):
        user_profiles.update_profile(configured._config.db_path, "carol", sms_phone_number="+15550100003")
        response = await client.patch(URL + "/bob", json={"sms_phone_number": "+15550100003"})
        assert response.status_code == 409
        assert response.json()["fields"] == ["sms_phone_number"]
        assert "carol" in response.json()["detail"]

    async def test_duplicate_whatsapp_is_409_naming_the_holder(self, client, configured):
        with db.get_db(configured._config.db_path) as conn:
            db.set_whatsapp_binding(conn, "carol", bootstrap_phone_number="+15550100004")
        response = await client.patch(URL + "/bob", json={"whatsapp_number": "+15550100004"})
        assert response.status_code == 409
        assert response.json()["fields"] == ["whatsapp_number"]
        assert "carol" in response.json()["detail"]

    async def test_same_number_for_sms_and_whatsapp_of_one_user_passes(self, client, configured):
        response = await client.patch(URL + "/bob", json={"sms_phone_number": "+15550100005",
                                                          "whatsapp_number": "+15550100005"})
        assert response.status_code == 200, response.text
        assert _binding(configured, "bob").bootstrap_phone_number == "+15550100005"

    async def test_one_bad_field_writes_nothing(self, client, configured):
        user_profiles.update_profile(configured._config.db_path, "carol", sms_phone_number="+15550100003")
        response = await client.patch(URL + "/bob", json={
            "display_name": "Changed", "whatsapp_number": "+15550100006",
            "sms_phone_number": "+15550100003",
        })
        assert response.status_code == 409
        assert _profile(configured, "bob").display_name == "Bob"
        assert _binding(configured, "bob") is None

    async def test_a_number_on_hold_does_not_stay_behind_on_sms(self, client, configured):
        """The hold is on the WhatsApp binding; a text would run as bob again."""
        number = "+15550100009"
        user_profiles.update_profile(configured._config.db_path, "bob", sms_phone_number=number)
        with db.get_db(configured._config.db_path) as conn:
            db.set_whatsapp_binding(conn, "bob", bootstrap_phone_number=number)
            conn.execute("UPDATE whatsapp_user_bindings SET held_at = datetime('now'), hold_id = 'h' "
                         "WHERE user_id = 'bob'")
        response = await client.patch(URL + "/bob", json={"whatsapp_number": ""})
        assert response.status_code == 409
        assert response.json()["fields"] == ["sms_phone_number"]
        assert _binding(configured, "bob").held_at

        response = await client.patch(URL + "/bob", json={"whatsapp_number": "", "sms_phone_number": ""})
        assert response.status_code == 200, response.text
        assert _binding(configured, "bob") is None

    async def test_unchanged_whatsapp_resubmit_keeps_the_enrollment(self, client, configured):
        with db.get_db(configured._config.db_path) as conn:
            db.set_whatsapp_binding(conn, "bob", bootstrap_phone_number="+15550100007")
            conn.execute("UPDATE whatsapp_user_bindings SET jid = 'j@s.whatsapp.net', provider = 'baileys', "
                         "last_user_message_at = '2026-10-01 10:00:00' WHERE user_id = 'bob'")
        response = await client.patch(URL + "/bob", json={"whatsapp_number": "+15550100007"})
        assert response.status_code == 200
        binding = _binding(configured, "bob")
        assert binding.jid == "j@s.whatsapp.net"
        assert binding.last_user_message_at == "2026-10-01 10:00:00"

    async def test_changed_whatsapp_number_discards_the_enrollment(self, client, configured):
        with db.get_db(configured._config.db_path) as conn:
            db.set_whatsapp_binding(conn, "bob", bootstrap_phone_number="+15550100007")
            conn.execute("UPDATE whatsapp_user_bindings SET jid = 'j@s.whatsapp.net', "
                         "last_user_message_at = '2026-10-01 10:00:00' WHERE user_id = 'bob'")
        response = await client.patch(URL + "/bob", json={"whatsapp_number": "+15550100008"})
        assert response.status_code == 200
        binding = _binding(configured, "bob")
        assert binding.bootstrap_phone_number == "+15550100008"
        assert binding.jid == ""
        assert binding.last_user_message_at is None
        assert response.json()["whatsapp"]["status"] == "awaiting_first_message"

    async def test_empty_whatsapp_clears_the_binding(self, client, configured):
        with db.get_db(configured._config.db_path) as conn:
            db.set_whatsapp_binding(conn, "bob", bootstrap_phone_number="+15550100007")
        response = await client.patch(URL + "/bob", json={"whatsapp_number": ""})
        assert response.status_code == 200
        assert _binding(configured, "bob") is None
        assert response.json()["whatsapp"]["status"] == "unbound"

    async def test_empty_whatsapp_clears_a_bsuid_only_binding(self, client, configured):
        with db.get_db(configured._config.db_path) as conn:
            db.set_whatsapp_binding(conn, "bob", bsuid="US.1")
        response = await client.patch(URL + "/bob", json={"whatsapp_number": ""})
        assert response.status_code == 200
        assert _binding(configured, "bob") is None

    async def test_null_whatsapp_is_refused_and_keeps_the_binding(self, client, configured):
        with db.get_db(configured._config.db_path) as conn:
            db.set_whatsapp_binding(conn, "bob", bootstrap_phone_number="+15550100007")
        response = await client.patch(URL + "/bob", json={"whatsapp_number": None})
        assert response.status_code == 400
        assert _binding(configured, "bob").bootstrap_phone_number == "+15550100007"

    async def test_missing_profile_is_404(self, client):
        assert (await client.patch(URL + "/nobody", json={"display_name": "x"})).status_code == 404

    async def test_log_line_names_fields_not_values(self, client, caplog):
        caplog.set_level(logging.INFO, logger="istota.webui.app")
        await client.patch(URL + "/bob", json={"sms_phone_number": "+15550100011"})
        lines = [r.getMessage() for r in caplog.records if "admin_user_update" in r.getMessage()]
        assert lines == ["admin_user_update admin=alice user=bob fields=['sms_phone_number'] managed_refused=[]"]
        assert "+15550100011" not in caplog.text

    async def test_conflict_log_names_kind_not_holder(self, client, configured, caplog):
        user_profiles.update_profile(configured._config.db_path, "carol", sms_phone_number="+15550100003")
        caplog.set_level(logging.INFO, logger="istota.webui.app")
        await client.patch(URL + "/bob", json={"sms_phone_number": "+15550100003"})
        lines = [r.getMessage() for r in caplog.records if "admin_user_conflict" in r.getMessage()]
        assert lines == ["admin_user_conflict admin=alice user=bob kind=sms"]


class TestNotifications:
    async def test_contact_change_of_another_user_notifies_them(self, client, configured, delivered):
        response = await client.patch(URL + "/bob", json={"sms_phone_number": "+15550100012",
                                                          "whatsapp_number": "+15550100013"})
        assert response.status_code == 200
        rows = _notifications(configured, "bob")
        assert len(rows) == 1
        assert rows[0]["title"] == "An administrator changed your contact details"
        assert "SMS number" in rows[0]["body"] and "WhatsApp number" in rows[0]["body"]
        assert "Alice" in rows[0]["body"]
        assert "+1555" not in rows[0]["body"]
        # Handed to the daemon, never sent from the web process (ISSUE-702).
        assert delivered == []
        assert [r["key"] for r in _hand_offs(configured)] == [f"request:{rows[0]['id']}"]
        from istota.notifications.store import deliver_handed_off

        deliver_handed_off(configured._config)
        assert delivered == ["bob"]

    async def test_admin_editing_their_own_row_is_not_notified(self, client, configured, delivered):
        response = await client.patch(URL + "/alice", json={"sms_phone_number": "+15550100014"})
        assert response.status_code == 200
        assert _notifications(configured) == []
        assert delivered == []
        assert _hand_offs(configured) == []

    async def test_non_contact_fields_do_not_notify(self, client, configured, delivered):
        response = await client.patch(URL + "/bob", json={"display_name": "R", "max_background_workers": 2,
                                                          "trusted_email_senders": ["*@y.org"]})
        assert response.status_code == 200
        assert _notifications(configured) == []

    async def test_unchanged_contact_resubmit_does_not_notify(self, client, configured, delivered):
        user_profiles.update_profile(configured._config.db_path, "bob", sms_phone_number="+15550100015")
        await client.patch(URL + "/bob", json={"sms_phone_number": "+15550100015"})
        assert _notifications(configured) == []

    async def test_resolver_renders_stored_text_and_never_none(self, client, configured, delivered):
        from istota.notifications import sources

        await client.patch(URL + "/bob", json={"email_addresses": ["robert@example.com"]})
        resolver = sources.get_resolver("admin_profile_change")
        assert resolver is not None and resolver.auto_resolve_on_seen is True
        row = _notifications(configured, "bob")[0]
        with db.get_db(configured._config.db_path) as conn:
            from istota.notifications.store import _row_to_notification

            stored = conn.execute("SELECT * FROM notifications WHERE id = ?", (row["id"],)).fetchone()
            view = resolver.resolve(configured._config, conn, _row_to_notification(stored))
        assert view is not None
        assert "email addresses" in view.body
        assert view.actions == () and view.link is None

    def test_dedup_key_is_bounded(self):
        from istota.notifications.resolvers import admin_profile_change as source

        assert source.dedup_key(["sms_phone_number", "../x", "email_addresses"]) == \
            "fields:email_addresses+sms_phone_number"


class TestWhatsAppReset:
    async def test_keeps_the_number_and_clears_the_identity(self, client, configured):
        with db.get_db(configured._config.db_path) as conn:
            db.set_whatsapp_binding(conn, "bob", bootstrap_phone_number="+15550100016", bsuid="US.2")
            conn.execute("UPDATE whatsapp_user_bindings SET opted_out_at = '2026-01-01' WHERE user_id = 'bob'")
        response = await client.post(URL + "/bob/whatsapp/reset")
        assert response.status_code == 200
        binding = _binding(configured, "bob")
        assert binding.bootstrap_phone_number == "+15550100016"
        assert binding.bsuid == "" and binding.opted_out_at is None
        assert response.json()["whatsapp"]["status"] == "awaiting_first_message"

    async def test_no_binding_is_400(self, client):
        assert (await client.post(URL + "/bob/whatsapp/reset")).status_code == 400


class TestIdentityPut:
    async def test_attach_with_address_append(self, client, configured, delivered):
        response = await put_identity(client, "carol", {"email": " Carol@Example.com ", "add_to_addresses": True})
        assert response.status_code == 200, response.text
        assert web_auth.get_identity(configured._config.db_path, "carol").email == "carol@example.com"
        assert _profile(configured, "carol").email_addresses == ["carol@example.com"]
        assert response.json()["identity"]["email"] == "carol@example.com"
        rows = _notifications(configured, "carol")
        body = rows[0]["body"]
        assert "login email" in body and "email addresses" in body
        assert delivered == []
        assert [r["key"] for r in _hand_offs(configured)] == [f"request:{rows[0]['id']}"]

    async def test_change_bumps_epoch_and_voids_tokens(self, client, configured):
        path = configured._config.db_path
        before = web_auth.get_identity(path, "bob")
        token = web_auth.issue_token(path, "bob", "enrol", 3600)
        response = await put_identity(client, "bob", {"email": "robert@example.com"})
        assert response.status_code == 200
        after = web_auth.get_identity(path, "bob")
        assert after.email == "robert@example.com"
        assert after.credential_epoch > before.credential_epoch
        assert web_auth.peek_token(path, token, "enrol") is None

    async def test_append_skipped_when_managed(self, client, configured):
        _manage(configured, "carol", "email_addresses")
        response = await put_identity(client, "carol", {"email": "carol@example.com", "add_to_addresses": True})
        assert response.status_code == 200
        assert response.json()["addresses_skipped"] == "managed"
        assert _profile(configured, "carol").email_addresses == []

    async def test_login_held_by_another_user_is_400(self, client, configured):
        response = await put_identity(client, "carol", {"email": "bob@example.com"})
        assert response.status_code == 400
        assert "bob" in response.json()["detail"]
        assert web_auth.get_identity(configured._config.db_path, "carol") is None

    async def test_address_held_in_another_users_addresses_is_400(self, client, configured):
        user_profiles.update_profile(configured._config.db_path, "bob", email_addresses=["shared@example.com"])
        response = await put_identity(client, "carol", {"email": "shared@example.com"})
        assert response.status_code == 400
        assert "bob" in response.json()["detail"]
        assert web_auth.get_identity(configured._config.db_path, "carol") is None

    async def test_unchanged_login_beside_a_stored_duplicate_passes(self, client, configured):
        user_profiles.update_profile(configured._config.db_path, "carol", email_addresses=["bob@example.com"])
        response = await put_identity(client, "bob", {"email": "bob@example.com"})
        assert response.status_code == 200

    async def test_invite_failure_is_502_with_the_identity_kept(self, client, configured, monkeypatch):
        monkeypatch.setattr(configured.web_auth_mail, "send_auth_email", lambda *args: False)
        response = await put_identity(client, "carol", {"email": "carol@example.com", "invite": True})
        assert response.status_code == 502
        assert "identity is saved" in response.json()["detail"]
        assert web_auth.get_identity(configured._config.db_path, "carol").email == "carol@example.com"

    async def test_invite_sends(self, client, configured, monkeypatch):
        mail = []
        monkeypatch.setattr(configured.web_auth_mail, "send_auth_email", lambda *args: mail.append(args) or True)
        response = await put_identity(client, "carol", {"email": "carol@example.com", "invite": True})
        assert response.status_code == 200
        assert mail[0][1] == "carol@example.com"

    async def test_requires_email_sign_in(self, client, configured, monkeypatch):
        monkeypatch.setattr(configured._config, "web", WebConfig(auth=["nextcloud"]))
        response = await put_identity(client, "carol", {"email": "carol@example.com"})
        assert response.status_code == 400

    async def test_missing_profile_is_404(self, client):
        response = await put_identity(client, "nobody", {"email": "n@example.com"})
        assert response.status_code == 404


async def test_attach_preserves_case_and_profile_and_ends_sessions(client, configured):
    path = configured._config.db_path
    user_profiles.ensure_profile(path, "Legacy.User", display_name="Original", timezone="Europe/Paris")
    before = _profile(configured, "Legacy.User")
    async with AsyncClient(transport=ASGITransport(app=configured.app), base_url="https://example.com") as other:
        session(other, configured, "Legacy.User")
        assert (await other.get("/istota/api/me")).status_code == 200
        assert (await put_identity(client, "Legacy.User", {"email": "legacy@example.com"})).status_code == 200
        assert _profile(configured, "Legacy.User") == before
        assert (await other.get("/istota/api/me")).status_code == 401


async def test_create_refuses_an_address_another_user_routes(client, configured):
    user_profiles.update_profile(configured._config.db_path, "bob", email_addresses=["shared@example.com"])
    response = await client.post(URL, json={"user_id": "dave", "email": "shared@example.com"})
    assert response.status_code == 400
    assert user_profiles.get_profile(configured._config.db_path, "dave") is None


class TestTheDevelopPermission:
    """"Let the bot write code for this user" on the Users page."""

    def _running_task(self, configured):
        with db.get_db(configured._config.db_path) as conn:
            task_id = db.create_task(conn, prompt="p", user_id="bob")
            conn.execute("UPDATE tasks SET status = 'running', worker_pid = 4242 WHERE id = ?", (task_id,))
        return task_id

    async def test_an_admin_gives_it_and_takes_it_away(self, client, configured, monkeypatch):
        from istota import permissions
        from istota.groups import rooms

        committed = []

        def signalled(pids):
            # Another connection: only a committed write is seen here.
            with db.get_db(configured._config.db_path) as conn:
                committed.append((pids, permissions.held(conn, "user", "bob")))

        monkeypatch.setattr(rooms, "signal_stopped_tasks", signalled)
        before = (await client.get(URL + "/bob")).json()
        assert (before["permissions"], before["holds_every_permission"]) == ([], False)
        assert before["options"]["developer_enabled"] is False

        given = await client.patch(URL + "/bob", json={"develop": True, "display_name": "Robert"})
        assert given.status_code == 200, given.text
        assert given.json()["permissions"] == ["develop"]
        assert given.json()["profile"]["display_name"] == "Robert"
        with db.get_db(configured._config.db_path) as conn:
            assert conn.execute("SELECT granted_by FROM permissions").fetchone()[0] == "alice"
            assert permissions.may(conn, configured._config, "bob", "develop") is True

        task_id = self._running_task(configured)
        # Another field leaves both alone.
        await client.patch(URL + "/bob", json={"display_name": "Bob"})
        taken = await client.patch(URL + "/bob", json={"develop": False})
        assert taken.json()["permissions"] == []
        with db.get_db(configured._config.db_path) as conn:
            assert conn.execute("SELECT cancel_requested FROM tasks WHERE id = ?", (task_id,)).fetchone()[0] == 1
        assert committed[-1] == ([4242], [])
        assert all(pids == [] for pids, _held in committed[:-1])

    async def test_a_refused_patch_changes_neither(self, client, configured):
        for body in ({"develop": "yes"}, {"develop": 1}, {"develop": None}):
            refused = await client.patch(URL + "/bob", json=body)
            assert (refused.status_code, refused.json()["fields"]) == (400, ["develop"])
        _manage(configured, "bob", "display_name")
        assert (await client.patch(URL + "/bob", json={"develop": True, "display_name": "R"})).status_code == 409
        assert (await client.get(URL + "/bob")).json()["permissions"] == []

    async def test_an_admin_holds_it_without_a_row(self, client):
        view = (await client.get(URL + "/alice")).json()
        assert (view["permissions"], view["holds_every_permission"]) == ([], True)

    async def test_nobody_gives_it_to_themselves(self, client, configured):
        session(client, configured, "bob")
        assert (await client.patch(URL + "/bob", json={"develop": True})).status_code == 403
