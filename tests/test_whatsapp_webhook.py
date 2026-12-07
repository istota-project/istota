"""The signed WhatsApp wire contract and the inbound transaction.

Three layers, and each one has a job the others cannot do.

`TestTheVerificationHandshake` and `TestTheSignedPostRoute` drive the real
FastAPI routes with real bytes, because the authentication boundary is bytes
and a header — a test that calls the normalizer with a dict has authenticated
nothing. `TestPayloadNormalization` drives the normalizer directly, because
walking every entry, change, message and status is a claim about payload
*shapes* and building forty signed requests to make it would say less. The rest
drive `handle_whatsapp_batch` on an open connection, the way the SMS suite
drives `handle_provider_event`, because the disposition ladder is database
behaviour rather than HTTP behaviour.

Private inbound turns now own canonical room rows. Authenticated identifiers,
phone numbers, BSUIDs, send ids and message bodies must still stay out of logs.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from istota import db
from istota.config import Config, UserConfig

from .support.whatsapp_config import build_whatsapp_config
from istota.transport.whatsapp import media, whatsapp_conversation_token
from istota.transport.whatsapp._types import (
    InboundWhatsAppEvent,
    WhatsAppInboundMedia,
    WhatsAppUserIdentity,
)
from istota.transport.ingest import describe_attachment_only_message
from istota.transport.whatsapp.webhook import (
    HELP_REPLY,
    MAX_WEBHOOK_BODY,
    MEDIA_FAILED_AUDIO_REPLY,
    MEDIA_FAILED_REPLY,
    MEDIA_ONLY_PROMPT,
    STOP_REPLY,
    UNSUPPORTED_REPLY,
    WhatsAppWebhookError,
    deliver_event_responses,
    handle_whatsapp_batch,
    normalize_payload,
    parse_webhook,
    verify_subscription,
)

WABA_ID = "123456789012345"
PHONE_NUMBER_ID = "223456789012345"
APP_SECRET = "wa-app-secret"
VERIFY_TOKEN = "wa-verify-token"
USER_WA_ID = "15551234567"
USER_NUMBER = "+15551234567"
USER_BSUID = "US.9876543210"
OTHER_BSUID = "US.1111111111"


# ---------------------------------------------------------------------------
# Fixtures and payload builders
# ---------------------------------------------------------------------------


def _config(tmp_path, *, enabled: bool = True, **overrides) -> Config:
    path = tmp_path / "istota.db"
    db.init_db(path)
    fields = dict(
        enabled=enabled,
        waba_id=WABA_ID,
        phone_number_id=PHONE_NUMBER_ID,
        business_phone_number="+15551230000",
        access_token="wa-access-token",
        app_secret=APP_SECRET,
        verify_token=VERIFY_TOKEN,
        business_timezone="UTC",
    )
    fields.update(overrides)
    config = Config(
        db_path=path,
        temp_dir=tmp_path / "tmp",
        whatsapp=build_whatsapp_config(**fields),
        users={"alice": UserConfig()},
    )
    config.site.hostname = "assistant.example.com"
    return config


def _bind(config, user_id="alice", **kwargs):
    with db.get_db(config.db_path) as conn:
        return db.set_whatsapp_binding(conn, user_id, **kwargs)


def _contact(*, bsuid=USER_BSUID, wa_id=USER_WA_ID, username=None, name="Alice"):
    contact: dict = {"user_id": bsuid, "profile": {"name": name}}
    if wa_id is not None:
        contact["wa_id"] = wa_id
    if username is not None:
        contact["profile"]["username"] = username
    return contact


def _text_message(*, message_id="wamid.001", text="check the backup", sender=None,
                  timestamp=None, **extra):
    message = {
        "id": message_id,
        "from": sender if sender is not None else USER_BSUID,
        "timestamp": str(int((timestamp or datetime.now(timezone.utc)).timestamp())),
        "type": "text",
        "text": {"body": text},
    }
    message.update(extra)
    return message


def _button_message(*, message_id="wamid.btn", payload="confirm:7:yes", sender=None):
    return {
        "id": message_id,
        "from": sender if sender is not None else USER_BSUID,
        "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
        "type": "interactive",
        "interactive": {
            "type": "button_reply",
            "button_reply": {"id": payload, "title": "Yes"},
        },
    }


def _value(*, contacts=None, messages=None, statuses=None,
           phone_number_id=PHONE_NUMBER_ID, messaging_product="whatsapp"):
    value: dict = {
        "messaging_product": messaging_product,
        "metadata": {
            "display_phone_number": "15551230000",
            "phone_number_id": phone_number_id,
        },
    }
    if contacts is not None:
        value["contacts"] = contacts
    if messages is not None:
        value["messages"] = messages
    if statuses is not None:
        value["statuses"] = statuses
    return value


def _payload(*values, waba_id=WABA_ID, obj="whatsapp_business_account", field="messages"):
    return {
        "object": obj,
        "entry": [
            {
                "id": waba_id,
                "changes": [{"field": field, "value": value} for value in values],
            }
        ],
    }


def _text_payload(**message_kwargs):
    contact = message_kwargs.pop("contact", None) or _contact()
    return _payload(_value(contacts=[contact], messages=[_text_message(**message_kwargs)]))


def _body(payload) -> bytes:
    return json.dumps(payload).encode()


def _sign(raw: bytes, secret: str = APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def _post_headers(raw: bytes, *, secret: str = APP_SECRET, signature=None):
    return {
        "content-type": "application/json",
        "X-Hub-Signature-256": _sign(raw, secret) if signature is None else signature,
    }


def _receiver(config, monkeypatch):
    """The real FastAPI app with this test's config bound into it."""
    from istota.webui import webhook_receiver

    monkeypatch.setattr(webhook_receiver, "_config", config)
    return TestClient(webhook_receiver.app)


def _handle(config, payload, *, conn=None):
    events = normalize_payload(config, payload)
    if conn is not None:
        return handle_whatsapp_batch(conn, config, events)
    with db.get_db(config.db_path) as connection:
        return handle_whatsapp_batch(connection, config, events)


def _dispositions(results):
    return [result.disposition for result in results]


def _istota_log(caplog) -> str:
    """Only records istota's own loggers emitted.

    `caplog.text` also carries the httpx client inside `TestClient` logging the
    request line it sent — a fact about the harness, not about the product.
    """
    return "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("istota")
    )


def _counts(config, *tables):
    with db.get_db(config.db_path) as conn:
        return [
            conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in tables
        ]


# ---------------------------------------------------------------------------
# GET: Meta's subscription handshake
# ---------------------------------------------------------------------------


class TestTheVerificationHandshake:
    def test_the_matching_token_gets_the_challenge_back_as_plain_text(
        self, tmp_path, monkeypatch,
    ):
        client = _receiver(_config(tmp_path), monkeypatch)

        response = client.get(
            "/webhooks/whatsapp",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": VERIFY_TOKEN,
                "hub.challenge": "1158201444",
            },
        )

        assert response.status_code == 200
        assert response.text == "1158201444"
        assert response.headers["content-type"].startswith("text/plain")

    @pytest.mark.parametrize(
        "params, status",
        [
            ({"hub.mode": "subscribe", "hub.verify_token": "wrong",
              "hub.challenge": "1"}, 403),
            ({"hub.mode": "subscribe", "hub.verify_token": "",
              "hub.challenge": "1"}, 403),
            ({"hub.verify_token": VERIFY_TOKEN, "hub.challenge": "1"}, 400),
            ({"hub.mode": "unsubscribe", "hub.verify_token": VERIFY_TOKEN,
              "hub.challenge": "1"}, 400),
            ({"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN,
              "hub.challenge": "<script>x</script>"}, 400),
            ({"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN,
              "hub.challenge": ""}, 400),
            ({"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN,
              "hub.challenge": "1" * 200}, 400),
        ],
    )
    def test_every_other_handshake_is_refused(
        self, tmp_path, monkeypatch, params, status,
    ):
        client = _receiver(_config(tmp_path), monkeypatch)

        assert client.get("/webhooks/whatsapp", params=params).status_code == status

    def test_a_prefix_of_the_token_is_not_accepted(self, tmp_path):
        config = _config(tmp_path)

        with pytest.raises(WhatsAppWebhookError) as excinfo:
            verify_subscription(config, {
                "hub.mode": "subscribe",
                "hub.verify_token": VERIFY_TOKEN[:-1],
                "hub.challenge": "1",
            })
        assert excinfo.value.status_code == 403

    @pytest.mark.parametrize("token", ["tokën", "\u0442\u043e\u043a\u0435\u043d", "é" * 40])
    def test_a_non_ascii_token_is_refused_rather_than_raising(
        self, tmp_path, monkeypatch, token,
    ):
        """`hmac.compare_digest` raises TypeError on a non-ASCII `str`.

        One unauthenticated GET, and the route caught only
        `WhatsAppWebhookError`, so it escaped as a 500 with a traceback in the
        app log. `client.verify_signature` documents this exact hazard for the
        signature header and guards it; the handshake repeated the mistake on
        the other secret comparison.
        """
        client = _receiver(_config(tmp_path), monkeypatch)

        response = client.get("/webhooks/whatsapp", params={
            "hub.mode": "subscribe", "hub.verify_token": token,
            "hub.challenge": "1234",
        })

        assert response.status_code == 403

    def test_a_non_ascii_decimal_challenge_is_not_reflected(self, tmp_path):
        """`isdecimal()` is True for Arabic-Indic and a dozen other digit sets.

        The comment above `MAX_CHALLENGE_CHARS` says the shape is bounded
        rather than reflected as given; without an `isascii()` beside it, it
        was not.
        """
        config = _config(tmp_path)

        with pytest.raises(WhatsAppWebhookError) as excinfo:
            verify_subscription(config, {
                "hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN,
                "hub.challenge": "١٢٣",
            })
        assert excinfo.value.status_code == 400

    def test_a_disabled_transport_has_no_endpoint(self, tmp_path, monkeypatch):
        client = _receiver(_config(tmp_path, enabled=False), monkeypatch)

        assert client.get("/webhooks/whatsapp", params={
            "hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN,
            "hub.challenge": "1",
        }).status_code == 404

    def test_an_enabled_transport_with_no_verify_token_refuses_rather_than_matching_empty(
        self, tmp_path, monkeypatch,
    ):
        client = _receiver(_config(tmp_path, verify_token=""), monkeypatch)

        response = client.get("/webhooks/whatsapp", params={
            "hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "1",
        })

        assert response.status_code == 503

    def test_the_verify_token_never_reaches_a_log_line(
        self, tmp_path, monkeypatch, caplog,
    ):
        """istota's own records only.

        The httpx client inside `TestClient` logs the request line it sent,
        query string and all, which is a fact about the harness. The
        deployment's equivalent is nginx's access log, and the answer to that
        one is nginx configuration rather than anything istota can assert.
        """
        caplog.set_level("DEBUG")
        client = _receiver(_config(tmp_path), monkeypatch)

        client.get("/webhooks/whatsapp", params={
            "hub.mode": "subscribe", "hub.verify_token": "guessed-token",
            "hub.challenge": "1",
        })

        ours = _istota_log(caplog)
        assert "whatsapp.verify.rejected" in ours
        assert VERIFY_TOKEN not in ours
        assert "guessed-token" not in ours


# ---------------------------------------------------------------------------
# POST: bounds, signature, and the acknowledgement contract
# ---------------------------------------------------------------------------


class TestTheSignedPostRoute:
    def test_a_correctly_signed_batch_is_acknowledged_and_creates_the_task(
        self, tmp_path, monkeypatch,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER)
        client = _receiver(config, monkeypatch)
        raw = _body(_text_payload())

        response = client.post(
            "/webhooks/whatsapp", content=raw, headers=_post_headers(raw),
        )

        assert response.status_code == 200
        assert response.content == b""
        assert _counts(config, "processed_whatsapp") == [1]

    @pytest.mark.parametrize(
        "signature",
        [
            None,                       # header absent entirely
            "",
            "sha256=" + "0" * 64,
            "not-a-signature",
        ],
    )
    def test_a_bad_signature_is_403_with_no_database_write(
        self, tmp_path, monkeypatch, signature,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER)
        client = _receiver(config, monkeypatch)
        raw = _body(_text_payload())
        headers = {"content-type": "application/json"}
        if signature is not None:
            headers["X-Hub-Signature-256"] = signature

        response = client.post("/webhooks/whatsapp", content=raw, headers=headers)

        assert response.status_code == 403
        assert _counts(config, "processed_whatsapp", "tasks") == [0, 0]

    def test_a_signature_from_another_app_secret_is_refused(
        self, tmp_path, monkeypatch,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER)
        client = _receiver(config, monkeypatch)
        raw = _body(_text_payload())

        response = client.post(
            "/webhooks/whatsapp", content=raw,
            headers=_post_headers(raw, secret="someone-elses-secret"),
        )

        assert response.status_code == 403
        assert _counts(config, "processed_whatsapp") == [0]

    def test_one_edited_byte_after_signing_is_refused(self, tmp_path, monkeypatch):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER)
        client = _receiver(config, monkeypatch)
        raw = _body(_text_payload())
        signature = _sign(raw)
        tampered = raw.replace(b"check the backup", b"check the backuq")
        assert len(tampered) == len(raw)

        response = client.post(
            "/webhooks/whatsapp", content=tampered,
            headers={"content-type": "application/json",
                     "X-Hub-Signature-256": signature},
        )

        assert response.status_code == 403
        assert _counts(config, "processed_whatsapp") == [0]

    def test_the_signature_is_checked_before_the_json_is_decoded(self, tmp_path):
        """Unparseable bytes with a bad signature answer 403, never 400.

        A 400 here would say the body was read, which is the thing a signature
        check exists to happen first. It is also the difference between a
        rejected request and a JSON parser fed attacker bytes.
        """
        config = _config(tmp_path)
        raw = b"{not json at all"

        with pytest.raises(WhatsAppWebhookError) as excinfo:
            parse_webhook(
                config, raw,
                {"content-type": "application/json",
                 "X-Hub-Signature-256": "sha256=" + "0" * 64},
            )
        assert excinfo.value.status_code == 403

    def test_an_authenticated_but_unparseable_body_is_400(self, tmp_path):
        config = _config(tmp_path)
        raw = b"{not json at all"

        with pytest.raises(WhatsAppWebhookError) as excinfo:
            parse_webhook(config, raw, _post_headers(raw))
        assert excinfo.value.status_code == 400

    def test_a_deeply_nested_body_is_400_rather_than_a_stack_overflow(self, tmp_path):
        """`RecursionError` is not a `ValueError` and was caught by nothing.

        The sender is authenticated, so this is Meta or a secret holder rather
        than a public denial of service — but a 500 and a traceback is still
        the wrong answer to something this module's contract calls malformed.
        """
        config = _config(tmp_path)
        raw = b"[" * 60000 + b"]" * 60000

        with pytest.raises(WhatsAppWebhookError) as excinfo:
            parse_webhook(config, raw, _post_headers(raw))
        assert excinfo.value.status_code == 400

    def test_an_oversize_body_is_refused_before_the_signature(
        self, tmp_path, monkeypatch,
    ):
        config = _config(tmp_path)
        client = _receiver(config, monkeypatch)
        filler = "x" * (MAX_WEBHOOK_BODY + 1024)
        raw = _body(_text_payload(text=filler))
        assert len(raw) > MAX_WEBHOOK_BODY

        response = client.post(
            "/webhooks/whatsapp", content=raw, headers=_post_headers(raw),
        )

        assert response.status_code == 413
        assert _counts(config, "processed_whatsapp") == [0]

    def test_the_cap_is_the_256_kib_the_spec_names(self):
        assert MAX_WEBHOOK_BODY == 256 * 1024

    @pytest.mark.parametrize(
        "content_type", ["application/x-www-form-urlencoded", "text/plain", ""],
    )
    def test_a_non_json_content_type_is_refused(self, tmp_path, content_type):
        config = _config(tmp_path)
        raw = _body(_text_payload())
        headers = _post_headers(raw)
        headers["content-type"] = content_type

        with pytest.raises(WhatsAppWebhookError) as excinfo:
            parse_webhook(config, raw, headers)
        assert excinfo.value.status_code == 415

    def test_a_json_content_type_with_a_charset_parameter_is_accepted(self, tmp_path):
        config = _config(tmp_path)
        raw = _body(_text_payload())
        headers = _post_headers(raw)
        headers["content-type"] = "application/json; charset=utf-8"

        assert len(parse_webhook(config, raw, headers)) == 1

    def test_an_enabled_transport_with_no_app_secret_refuses_every_post(self, tmp_path):
        """The `pywa` configuration the spec calls silently disabled validation.

        With no secret the validator would verify an HMAC under an empty key,
        which any caller can compute. The route must refuse to serve at all.
        """
        config = _config(tmp_path, app_secret="")
        raw = _body(_text_payload())

        with pytest.raises(WhatsAppWebhookError) as excinfo:
            parse_webhook(config, raw, _post_headers(raw, secret=""))
        assert excinfo.value.status_code == 503

    def test_a_database_failure_rolls_back_and_answers_503(self, tmp_path, monkeypatch):
        """The retryable path. Nothing may be half-applied and acknowledged."""
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER)
        client = _receiver(config, monkeypatch)
        raw = _body(_body_two_messages())

        real_ingest = None
        from istota.transport.whatsapp import webhook as webhook_module

        real_ingest = webhook_module.record_whatsapp_turn
        calls = {"n": 0}

        def fail_on_second(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise sqlite3.OperationalError("disk I/O error")
            return real_ingest(*args, **kwargs)

        monkeypatch.setattr(webhook_module, "record_whatsapp_turn", fail_on_second)

        response = client.post(
            "/webhooks/whatsapp", content=raw, headers=_post_headers(raw),
        )

        assert response.status_code == 503
        # The first message's claim, its task and the binding touch all went
        # with the rollback: a partially applied batch that answered 200 would
        # never be retried and the second message would be lost for good.
        assert _counts(config, "processed_whatsapp", "tasks", "rooms", "room_bindings", "room_members", "messages", "room_token_migration") == [0] * 7
        with db.get_db(config.db_path) as conn:
            assert db.get_whatsapp_binding(conn, "alice").bsuid == ""

    def test_an_oversized_callback_id_is_answered_not_redelivered_forever(
        self, tmp_path, monkeypatch,
    ):
        """ISSUE-1070: a button id SQLite cannot bind must not 503 the batch.

        `confirm:<20 digits>:yes` passed the decimal check, converted in Python
        and raised `OverflowError` from sqlite3 in `get_task`. The batch rolled
        back and answered 503, Meta redelivered it, and it failed the same way
        each time, taking the text message beside it down too.
        """
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER)
        client = _receiver(config, monkeypatch)
        raw = _body(_payload(_value(
            contacts=[_contact()],
            messages=[
                _text_message(message_id="wamid.ok", text="hello"),
                _button_message(message_id="wamid.bad",
                                payload=f"confirm:{'9' * 20}:yes"),
            ],
        )))

        statuses = [
            client.post(
                "/webhooks/whatsapp", content=raw, headers=_post_headers(raw),
            ).status_code
            for _ in range(3)
        ]

        assert statuses == [200, 200, 200]
        assert _counts(config, "processed_whatsapp", "tasks") == [2, 1]

    def test_the_route_never_logs_the_body_the_number_or_the_bsuid(
        self, tmp_path, monkeypatch, caplog,
    ):
        caplog.set_level("DEBUG")
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER)
        client = _receiver(config, monkeypatch)
        raw = _body(_text_payload(text="my bank code is 4242"))

        client.post("/webhooks/whatsapp", content=raw, headers=_post_headers(raw))

        ours = _istota_log(caplog)
        # The watermark. Without it this is a pure negative that stays green if
        # the accepted-path logging is deleted outright, which would be a
        # regression rather than a pass.
        assert "whatsapp.inbound.accepted" in ours
        for secret in ("my bank code is 4242", USER_NUMBER, USER_WA_ID,
                       USER_BSUID, APP_SECRET, "wa-access-token"):
            assert secret not in ours


def _body_two_messages():
    return _payload(_value(
        contacts=[_contact()],
        messages=[
            _text_message(message_id="wamid.first", text="first"),
            _text_message(message_id="wamid.second", text="second"),
        ],
    ))


# ---------------------------------------------------------------------------
# Normalization: every entry, change, message and status
# ---------------------------------------------------------------------------


class TestPayloadNormalization:
    def test_every_entry_change_message_and_status_is_walked(self, tmp_path):
        """PyWa reads `entry[0]["changes"][0]["value"]["messages"][0]`.

        That is the whole reason the normalizer is local. A batch Meta is
        entitled to send would lose everything but its first element.
        """
        config = _config(tmp_path)
        payload = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": WABA_ID,
                    "changes": [
                        {"field": "messages", "value": _value(
                            contacts=[_contact()],
                            messages=[_text_message(message_id="wamid.a", text="a")],
                        )},
                        {"field": "messages", "value": _value(
                            contacts=[_contact()],
                            messages=[_text_message(message_id="wamid.b", text="b")],
                            statuses=[_status(message_id="wamid.out1")],
                        )},
                    ],
                },
                {
                    "id": WABA_ID,
                    "changes": [
                        {"field": "messages", "value": _value(
                            contacts=[_contact()],
                            messages=[_text_message(message_id="wamid.c", text="c")],
                            statuses=[_status(message_id="wamid.out2",
                                              status="delivered")],
                        )},
                    ],
                },
            ],
        }

        events = normalize_payload(config, payload)

        assert [getattr(e, "message_id") for e in events] == [
            "wamid.a", "wamid.b", "wamid.out1", "wamid.c", "wamid.out2",
        ]
        assert [e.text for e in events if hasattr(e, "text")] == ["a", "b", "c"]

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"waba_id": "999999999999999"},
            {"obj": "page"},
        ],
    )
    def test_another_waba_or_object_is_refused_with_403(self, tmp_path, kwargs):
        config = _config(tmp_path)

        with pytest.raises(WhatsAppWebhookError) as excinfo:
            normalize_payload(config, _payload(
                _value(contacts=[_contact()], messages=[_text_message()]), **kwargs,
            ))
        assert excinfo.value.status_code == 403

    @pytest.mark.parametrize(
        "value_kwargs",
        [
            {"phone_number_id": "999999999999999"},
            {"messaging_product": "instagram"},
        ],
    )
    def test_another_phone_number_or_product_is_refused_with_403(
        self, tmp_path, value_kwargs,
    ):
        config = _config(tmp_path)

        with pytest.raises(WhatsAppWebhookError) as excinfo:
            normalize_payload(config, _payload(_value(
                contacts=[_contact()], messages=[_text_message()], **value_kwargs,
            )))
        assert excinfo.value.status_code == 403

    def test_an_unknown_field_is_acknowledged_and_logged_by_name_only(
        self, tmp_path, caplog,
    ):
        caplog.set_level("INFO")
        config = _config(tmp_path)

        events = normalize_payload(config, _payload(
            _value(contacts=[_contact()], messages=[_text_message()]),
            field="smb_message_echoes",
        ))

        assert events == []
        assert "smb_message_echoes" in caplog.text
        assert USER_BSUID not in caplog.text
        assert "check the backup" not in caplog.text

    @pytest.mark.parametrize(
        "payload",
        [
            [],
            {"object": "whatsapp_business_account"},
            {"object": "whatsapp_business_account", "entry": {}},
            {"object": "whatsapp_business_account", "entry": [{"id": WABA_ID}]},
            {"object": "whatsapp_business_account",
             "entry": [{"id": WABA_ID, "changes": [{"field": "messages"}]}]},
        ],
    )
    def test_a_malformed_envelope_is_400_and_yields_no_partial_batch(
        self, tmp_path, payload,
    ):
        config = _config(tmp_path)

        with pytest.raises(WhatsAppWebhookError) as excinfo:
            normalize_payload(config, payload)
        assert excinfo.value.status_code == 400

    def test_a_malformed_item_beside_a_good_one_yields_nothing_at_all(self, tmp_path):
        """No partial acknowledgement of an uncommitted batch.

        Normalization runs to completion before the transaction opens, so a
        broken element cannot leave the first message applied and the rest
        dropped behind a 200.
        """
        config = _config(tmp_path)

        with pytest.raises(WhatsAppWebhookError):
            normalize_payload(config, _payload(_value(
                contacts=[_contact()],
                messages=[
                    _text_message(message_id="wamid.good"),
                    {"id": "wamid.broken", "type": "text"},   # no timestamp
                ],
            )))

    def test_a_message_is_paired_with_its_own_sender(self, tmp_path):
        """Two senders in one change value must not be attributed positionally.

        Getting this wrong is a principal takeover, not a mislabelled row: the
        identity decides which Istota user the message may act as.
        """
        config = _config(tmp_path)
        events = normalize_payload(config, _payload(_value(
            contacts=[_contact(bsuid=OTHER_BSUID, wa_id="15559998888"), _contact()],
            messages=[
                _text_message(message_id="wamid.mine", sender=USER_BSUID),
                _text_message(message_id="wamid.theirs", sender=OTHER_BSUID),
            ],
        )))

        assert [(e.message_id, e.from_user.bsuid) for e in events] == [
            ("wamid.mine", USER_BSUID),
            ("wamid.theirs", OTHER_BSUID),
        ]

    def test_a_sender_matching_no_contact_yields_no_identity_rather_than_a_guess(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        events = normalize_payload(config, _payload(_value(
            contacts=[_contact()],
            messages=[
                _text_message(message_id="wamid.x", sender="US.0000000000"),
                _text_message(message_id="wamid.y", sender=USER_BSUID),
            ],
        )))

        assert events[0].from_user.bsuid == ""
        assert events[1].from_user.bsuid == USER_BSUID

    @pytest.mark.parametrize("sender", [15551234567, ["US.9876543210"], {"a": 1}, True])
    def test_a_non_string_sender_yields_no_identity_rather_than_the_lone_contact(
        self, tmp_path, sender,
    ):
        """Present-but-malformed is not absent.

        `_optional_text` answers None for both, and the absent branch falls
        back to the single contact — so an int or a list in `from` was
        attributed to `contacts[0]`, which is the positional attribution the
        pairing rule exists to refuse, reached by the one door it was not
        watching.
        """
        config = _config(tmp_path)
        message = dict(_text_message())
        message["from"] = sender

        events = normalize_payload(config, _payload(_value(
            contacts=[_contact()], messages=[message],
        )))

        assert events[0].from_user.bsuid == ""

    def test_an_absent_sender_beside_one_contact_is_still_paired(self, tmp_path):
        """The control for the case above: absent really does fall back."""
        config = _config(tmp_path)
        message = dict(_text_message())
        del message["from"]

        events = normalize_payload(config, _payload(_value(
            contacts=[_contact()], messages=[message],
        )))

        assert events[0].from_user.bsuid == USER_BSUID

    def test_an_ignored_field_name_is_bounded_and_flattened_in_the_log(
        self, tmp_path, caplog,
    ):
        """The field name is a sender-chosen string up to the body cap.

        The admin Logs pane reads the rotating file back line by line, so a
        newline in it forges a record, and an unbounded one writes kilobytes
        per change element.
        """
        caplog.set_level("INFO")
        config = _config(tmp_path)

        normalize_payload(config, _payload(
            _value(contacts=[_contact()], messages=[_text_message()]),
            field="a\nINFO forged log line\n" + "z" * 5000,
        ))

        ours = _istota_log(caplog)
        assert "whatsapp.inbound.ignored_field" in ours
        assert "\n" not in ours.split("field=", 1)[1]
        assert "forged log line" not in ours
        assert len(ours.split("field=", 1)[1]) <= 64

    def test_a_username_only_contact_carries_no_wa_id(self, tmp_path):
        config = _config(tmp_path)
        events = normalize_payload(config, _payload(_value(
            contacts=[_contact(wa_id=None, username="alice.w")],
            messages=[_text_message()],
        )))

        assert events[0].from_user.wa_id is None
        assert events[0].from_user.username == "alice.w"
        assert events[0].from_user.bsuid == USER_BSUID

    def test_a_button_reply_becomes_callback_data_and_not_text(self, tmp_path):
        config = _config(tmp_path)
        events = normalize_payload(config, _payload(_value(
            contacts=[_contact()], messages=[_button_message()],
        )))

        assert events[0].message_type == "interactive"
        assert events[0].callback_data == "confirm:7:yes"
        assert events[0].text is None

    def test_a_template_quick_reply_becomes_callback_data(self, tmp_path):
        config = _config(tmp_path)
        events = normalize_payload(config, _payload(_value(
            contacts=[_contact()],
            messages=[{
                "id": "wamid.qr", "from": USER_BSUID, "type": "button",
                "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
                "button": {"payload": "confirm:9:no", "text": "No"},
            }],
        )))

        assert events[0].callback_data == "confirm:9:no"

    def test_a_reply_context_carries_the_parent_message_id(self, tmp_path):
        config = _config(tmp_path)
        events = normalize_payload(config, _payload(_value(
            contacts=[_contact()],
            messages=[_text_message(context={"id": "wamid.parent",
                                             "from": "15551230000"})],
        )))

        assert events[0].reply_to_message_id == "wamid.parent"

    def test_the_event_time_is_parsed_as_utc(self, tmp_path):
        config = _config(tmp_path)
        events = normalize_payload(config, _payload(_value(
            contacts=[_contact()],
            messages=[dict(_text_message(), timestamp="1757620000")],
        )))

        assert events[0].sent_at == datetime.fromtimestamp(1757620000, tz=timezone.utc)

    def test_a_status_carries_pricing_verbatim_and_infers_nothing(self, tmp_path):
        """PyWa's own `Pricing.from_dict` infers `billable` from the type.

        The spec forbids that: absent pricing data stays NULL, because a guess
        is what opens or fails to open the billing circuit.
        """
        config = _config(tmp_path)
        events = normalize_payload(config, _payload(_value(statuses=[
            _status(message_id="wamid.priced", status="sent", pricing={
                "billable": True, "pricing_model": "PMP",
                "category": "service", "type": "regular",
            }),
            _status(message_id="wamid.typed", status="sent", pricing={
                "pricing_model": "PMP", "category": "service", "type": "regular",
            }),
            _status(message_id="wamid.bare", status="sent"),
        ])))

        assert [(e.billable, e.pricing_category, e.pricing_type) for e in events] == [
            (True, "service", "regular"),
            (None, "service", "regular"),
            (None, None, None),
        ]

    def test_a_billable_of_the_wrong_type_is_refused_loudly(self, tmp_path, caplog):
        """Present-and-unreadable is not the same as absent, and only one of
        the two is safe to treat as silence.

        `billable` is the single input to the free-guard circuit. A Graph
        version that started sending `"true"` for `true` would leave the guard
        reading "Meta said nothing" for ever — no send blocked, and nothing in
        any log to say the guard had stopped working. The value is still
        refused, since deriving one is what the spec forbids, but the refusal
        is observable.
        """
        config = _config(tmp_path)
        with caplog.at_level("WARNING"):
            events = normalize_payload(config, _payload(_value(statuses=[
                _status(message_id="wamid.stringy", status="sent", pricing={
                    "billable": "true", "category": "service",
                }),
                _status(message_id="wamid.absent", status="sent", pricing={
                    "category": "service",
                }),
            ])))

        assert [e.billable for e in events] == [None, None]
        assert caplog.text.count("whatsapp.delivery.pricing_unreadable") == 1
        assert "str" in caplog.text

    def test_a_status_error_keeps_only_the_numeric_code(self, tmp_path):
        config = _config(tmp_path)
        events = normalize_payload(config, _payload(_value(statuses=[
            _status(message_id="wamid.failed", status="failed", errors=[{
                "code": 131047,
                "title": "Re-engagement message",
                "message": "Message failed to send because more than 24 hours "
                           "have passed since the customer last replied",
                "error_data": {"details": "the recipient +15551234567 is stale"},
            }]),
        ])))

        assert events[0].status == "failed"
        assert events[0].error_code == "131047"
        # Meta's prose and its error_data can carry a phone number; neither is
        # a field on the record at all.
        assert not any(
            "24 hours" in str(value) or USER_NUMBER in str(value)
            for value in vars(events[0]).values()
        )

    def test_an_unmapped_status_is_dropped_rather_than_invented(self, tmp_path):
        config = _config(tmp_path)
        events = normalize_payload(config, _payload(_value(statuses=[
            _status(message_id="wamid.played", status="played"),
            _status(message_id="wamid.sent", status="sent"),
        ])))

        assert [e.message_id for e in events] == ["wamid.sent"]

    def _image(self, config, **image):
        message = {
            "id": "wamid.img", "from": USER_BSUID,
            "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
            "type": "image", "image": image,
        }
        return normalize_payload(config, _payload(_value(
            contacts=[_contact()], messages=[message],
        )))[0]

    def test_an_image_carries_its_caption_as_text_and_its_id_as_media(
        self, tmp_path,
    ):
        config = _config(tmp_path)

        event = self._image(
            config, id="media-1", mime_type="image/jpeg", caption="what is this?",
        )

        assert event.message_type == "image"
        # The caption rides `text`, which is what makes every gate in
        # `_dispatch_inbound` apply to it with no new code.
        assert event.text == "what is this?"
        assert event.media.remote_id == "media-1"
        assert event.media.staged_path == ""
        assert event.media.error is None

    def test_an_uncaptioned_image_carries_no_text_and_still_carries_media(
        self, tmp_path,
    ):
        config = _config(tmp_path)

        event = self._image(config, id="media-1", mime_type="image/jpeg")

        assert event.text is None
        assert event.media.remote_id == "media-1"

    def test_a_declared_type_is_bounded_and_kept_off_a_forged_log_line(
        self, tmp_path,
    ):
        """The declared type reaches a log line and decides nothing — the
        sniff is what says what the bytes are."""
        config = _config(tmp_path)

        event = self._image(
            config, id="media-1", mime_type="image/jpeg\nWARNING forged " + "x" * 400,
        )

        assert "\n" not in event.media.mime_type
        assert len(event.media.mime_type) <= 128

    def test_a_group_image_carries_no_media_record_at_all(self, tmp_path):
        """Above everything: the fetch happens before the transaction's own
        group gate, so the record must not exist for a group message."""
        config = _config(tmp_path)
        message = {
            "id": "wamid.img", "from": USER_BSUID,
            "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
            "type": "image", "image": {"id": "media-1"},
            "group_id": "120363000000000000@g.us",
        }

        events = normalize_payload(config, _payload(_value(
            contacts=[_contact()], messages=[message],
        )))

        assert events[0].message_type == "group"
        assert events[0].media is None


def _status(*, message_id="wamid.out", status="sent", recipient_id=USER_WA_ID,
            timestamp=None, pricing=None, errors=None):
    payload = {
        "id": message_id,
        "status": status,
        "timestamp": str(int((timestamp or datetime.now(timezone.utc)).timestamp())),
        "recipient_id": recipient_id,
    }
    if pricing is not None:
        payload["pricing"] = pricing
    if errors is not None:
        payload["errors"] = errors
    return payload


# ---------------------------------------------------------------------------
# Identity resolution and enrollment
# ---------------------------------------------------------------------------


class TestIdentityAndEnrollment:
    def test_a_first_message_latches_the_bsuid_onto_the_bootstrap_number(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER)

        results = _handle(config, _text_payload())

        assert _dispositions(results) == ["task"]
        with db.get_db(config.db_path) as conn:
            binding = db.get_whatsapp_binding(conn, "alice")
        assert binding.bsuid == USER_BSUID
        assert binding.send_id == USER_BSUID
        assert binding.enrolled_at
        assert binding.bootstrap_phone_number == USER_NUMBER

    def test_a_later_message_matches_the_bsuid_and_not_the_number(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _handle(config, _payload(_value(
            contacts=[_contact(wa_id=None, username="alice.w")],
            messages=[_text_message(message_id="wamid.later")],
        )))

        assert _dispositions(results) == ["task"]

    def test_a_username_only_sender_with_no_binding_creates_nothing(
        self, tmp_path, caplog,
    ):
        caplog.set_level("INFO")
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER)

        results = _handle(config, _payload(_value(
            contacts=[_contact(bsuid=OTHER_BSUID, wa_id=None, username="mallory")],
            messages=[_text_message(sender=OTHER_BSUID)],
        )))

        assert _dispositions(results) == ["unknown_sender"]
        assert _counts(config, "processed_whatsapp", "tasks") == [0, 0]
        assert OTHER_BSUID not in caplog.text
        assert "mallory" not in caplog.text
        assert "whatsapp.inbound.rejected" in caplog.text

    def test_an_unknown_bsuid_with_an_unknown_number_creates_nothing(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER)

        results = _handle(config, _payload(_value(
            contacts=[_contact(bsuid=OTHER_BSUID, wa_id="15559998888")],
            messages=[_text_message(sender=OTHER_BSUID)],
        )))

        assert _dispositions(results) == ["unknown_sender"]
        assert _counts(config, "processed_whatsapp", "tasks") == [0, 0]

    def test_a_message_with_no_bsuid_is_never_resolved_by_number_alone(self, tmp_path):
        """Rule 1: a phone number is never sufficient identity.

        The `wa_id` here matches a configured bootstrap number exactly, and
        without a BSUID it still creates nothing — because the BSUID is the
        thing that survives a recycled line.
        """
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER)

        results = _handle(config, _payload(_value(
            contacts=[{"wa_id": USER_WA_ID, "profile": {"name": "Alice"}}],
            messages=[_text_message(sender=USER_WA_ID)],
        )))

        assert _dispositions(results) == ["unknown_sender"]
        assert _counts(config, "tasks") == [0]

    def test_a_recycled_number_never_takes_over_the_principal(self, tmp_path):
        """Rule 5. The bootstrap number matches; the stored BSUID does not.

        Either the line was reassigned by the carrier or the identity changed
        under us. Both are reasons to stop, not to rebind: latching the new
        BSUID would hand a stranger the Istota user's tasks, memory and
        confirmations.
        """
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _handle(config, _payload(_value(
            contacts=[_contact(bsuid=OTHER_BSUID, wa_id=USER_WA_ID)],
            messages=[_text_message(sender=OTHER_BSUID)],
        )))

        assert _dispositions(results) == ["identity_mismatch"]
        assert _counts(config, "processed_whatsapp", "tasks") == [0, 0]
        with db.get_db(config.db_path) as conn:
            assert db.get_whatsapp_binding(conn, "alice").bsuid == USER_BSUID

    def test_the_recycled_number_alert_is_written_once_and_never_over_whatsapp(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        payload = _payload(_value(
            contacts=[_contact(bsuid=OTHER_BSUID, wa_id=USER_WA_ID)],
            messages=[_text_message(sender=OTHER_BSUID)],
        ))

        first = _handle(config, payload)
        second = _handle(config, _payload(_value(
            contacts=[_contact(bsuid=OTHER_BSUID, wa_id=USER_WA_ID)],
            messages=[_text_message(message_id="wamid.again", sender=OTHER_BSUID)],
        )))

        assert len(first[0].pending_alerts) == 1
        with db.get_db(config.db_path) as conn:
            rows = conn.execute(
                "SELECT source, dedup_key, title, body FROM notifications"
            ).fetchall()
        assert len(rows) == 1, "the second sighting must bump, never duplicate"
        assert second[0].disposition == "identity_mismatch"
        for row in rows:
            for field in ("dedup_key", "title", "body"):
                assert OTHER_BSUID not in row[field]
                assert USER_NUMBER not in row[field]
                assert USER_WA_ID not in row[field]

    def test_one_identity_on_two_bootstrap_numbers_enrolls_only_the_first(
        self, tmp_path,
    ):
        """Two operators bootstrapped the same person on two numbers.

        The BSUID lookup runs before the phone lookup, so the second number
        never enrolls anything: the same identity resolves to the user it is
        already bound to, and bob's row stays empty. That ordering is the whole
        of rule 1 — once a BSUID binding exists, a number cannot make a second.
        """
        config = _config(tmp_path)
        config.users["bob"] = UserConfig()
        _bind(config, "alice", bootstrap_phone_number=USER_NUMBER)
        _bind(config, "bob", bootstrap_phone_number="+15557654321")

        first = _handle(config, _text_payload())
        second = _handle(config, _payload(_value(
            contacts=[_contact(wa_id="15557654321")],
            messages=[_text_message(message_id="wamid.second")],
        )))

        assert _dispositions(first) == ["task"]
        assert _dispositions(second) == ["task"]
        with db.get_db(config.db_path) as conn:
            alice = db.get_whatsapp_binding(conn, "alice")
            bob = db.get_whatsapp_binding(conn, "bob")
        assert alice.bsuid == USER_BSUID
        assert bob.bsuid == ""
        assert second[0].user_id == "alice"

    def test_a_latch_the_unique_indexes_refuse_fails_closed(self, tmp_path):
        """The `send_id` index catches what the BSUID lookup cannot.

        Alice's row carries a stale `send_id` — the shape a reset or an
        operator edit leaves behind — that happens to equal the BSUID now
        arriving on bob's bootstrap number. The BSUID lookup misses, the phone
        lookup finds bob, and the latch collides on `idx_whatsapp_binding_send_id`.
        The partial unique indexes are the arbiter for exactly this, and the
        loser must fail closed rather than take a destination the database says
        belongs to somebody else.
        """
        config = _config(tmp_path)
        config.users["bob"] = UserConfig()
        _bind(config, "alice", bootstrap_phone_number=USER_NUMBER,
              bsuid=OTHER_BSUID, send_id=USER_BSUID)
        _bind(config, "bob", bootstrap_phone_number="+15557654321")

        results = _handle(config, _payload(_value(
            contacts=[_contact(wa_id="15557654321")],
            messages=[_text_message(message_id="wamid.collide")],
        )))

        assert _dispositions(results) == ["identity_conflict"]
        assert _counts(config, "processed_whatsapp", "tasks") == [0, 0]
        with db.get_db(config.db_path) as conn:
            assert db.get_whatsapp_binding(conn, "bob").bsuid == ""
            assert db.get_whatsapp_binding(conn, "alice").send_id == USER_BSUID

    def test_a_row_that_gained_an_identity_mid_transaction_is_not_overwritten(
        self, tmp_path,
    ):
        """The conditional latch, driven directly.

        `handle_whatsapp_batch` takes `BEGIN IMMEDIATE`, so two batches for one
        user serialize and the second sees the committed BSUID rather than
        racing it — which means the `WHERE bsuid = ''` arm is unreachable
        through the webhook and has to be driven here. It is the guard that
        makes the read-then-write safe if that ordering ever changes.
        """
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        with db.get_db(config.db_path) as conn:
            assert db.latch_whatsapp_bsuid(
                conn, "alice", bsuid=OTHER_BSUID, send_id=OTHER_BSUID,
            ) is False
            assert db.get_whatsapp_binding(conn, "alice").bsuid == USER_BSUID

    def test_a_send_id_another_user_holds_does_not_break_this_users_messages(
        self, tmp_path,
    ):
        """The 503 loop. `send_id` carries a partial unique index.

        Alice is bound to a BSUID that also sits, stale, in bob's `send_id`.
        Every authenticated message from alice rewrote her `send_id` to that
        BSUID, hit the index, raised `IntegrityError` out of the batch, and the
        route answered 503 — which Meta redelivers against the same
        deterministic failure for ever, with no disposition row, no task and no
        alert. Her messages must keep working; the collision is an operator's
        problem, and the outbound side falls back to the bootstrap number.
        """
        config = _config(tmp_path)
        config.users["bob"] = UserConfig()
        _bind(config, "alice", bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        _bind(config, "bob", bootstrap_phone_number="+15557654321",
              bsuid=OTHER_BSUID, send_id=USER_BSUID)

        results = _handle(config, _text_payload())

        assert _dispositions(results) == ["task"]
        assert results[0].task_id is not None
        with db.get_db(config.db_path) as conn:
            alice = db.get_whatsapp_binding(conn, "alice")
            # Left alone rather than stolen from bob, and the rest of the touch
            # still landed — the service window above all, since losing that
            # would silently close her window on a message she just sent.
            assert alice.send_id == ""
            assert alice.last_user_message_at
            assert db.get_whatsapp_binding(conn, "bob").send_id == USER_BSUID

    def test_the_send_id_collision_raises_one_deduplicated_operator_alert(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        config.users["bob"] = UserConfig()
        _bind(config, "alice", bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        _bind(config, "bob", bootstrap_phone_number="+15557654321",
              bsuid=OTHER_BSUID, send_id=USER_BSUID)

        first = _handle(config, _text_payload(message_id="wamid.one"))
        _handle(config, _text_payload(message_id="wamid.two"))

        assert len(first[0].pending_alerts) == 1
        with db.get_db(config.db_path) as conn:
            rows = conn.execute(
                "SELECT dedup_key, title, body FROM notifications"
            ).fetchall()
        assert len(rows) == 1, "a user who keeps writing must bump, not duplicate"
        for field in ("dedup_key", "title", "body"):
            assert USER_BSUID not in rows[0][field]
            assert USER_NUMBER not in rows[0][field]

    def test_the_send_id_and_username_follow_an_authenticated_message(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        _handle(config, _payload(_value(
            contacts=[_contact(username="alice.w")],
            messages=[_text_message()],
        )))

        with db.get_db(config.db_path) as conn:
            binding = db.get_whatsapp_binding(conn, "alice")
        assert binding.send_id == USER_BSUID
        assert binding.username == "alice.w"
        assert binding.last_seen_at

    def test_a_disabled_transport_processes_nothing(self, tmp_path):
        config = _config(tmp_path, enabled=False)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _handle(config, _text_payload())

        assert _dispositions(results) == ["unconfigured"]
        assert _counts(config, "processed_whatsapp", "tasks") == [0, 0]


# ---------------------------------------------------------------------------
# The service window
# ---------------------------------------------------------------------------


class TestTheServiceWindowClock:
    def test_the_window_advances_to_the_authenticated_event_time(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        sent = datetime.now(timezone.utc) - timedelta(minutes=3)

        _handle(config, _text_payload(timestamp=sent))

        with db.get_db(config.db_path) as conn:
            stored = db.get_whatsapp_binding(conn, "alice").last_user_message_at
        assert stored == sent.strftime("%Y-%m-%d %H:%M:%S")

    def test_a_later_message_advances_the_window(self, tmp_path):
        """The `MAX` that authorises every free-form send, driven forwards.

        Without this the three cases below all run against a binding whose
        `last_user_message_at` is NULL, and a write-once `COALESCE` — a window
        that closes 24 hours after a user's *first* message and never reopens —
        keeps the whole file green. Measured: it did.
        """
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        first = datetime.now(timezone.utc) - timedelta(hours=3)
        second = datetime.now(timezone.utc) - timedelta(minutes=2)

        _handle(config, _text_payload(message_id="wamid.first", timestamp=first))
        with db.get_db(config.db_path) as conn:
            after_first = db.get_whatsapp_binding(conn, "alice").last_user_message_at
        _handle(config, _text_payload(message_id="wamid.second", timestamp=second))
        with db.get_db(config.db_path) as conn:
            after_second = db.get_whatsapp_binding(conn, "alice").last_user_message_at

        assert after_first == first.strftime("%Y-%m-%d %H:%M:%S")
        assert after_second == second.strftime("%Y-%m-%d %H:%M:%S")
        assert after_second > after_first

    def test_a_replayed_older_event_never_moves_the_window_backwards(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        recent = datetime.now(timezone.utc) - timedelta(minutes=1)
        old = datetime.now(timezone.utc) - timedelta(hours=6)

        _handle(config, _text_payload(message_id="wamid.recent", timestamp=recent))
        _handle(config, _text_payload(message_id="wamid.old", timestamp=old))

        with db.get_db(config.db_path) as conn:
            stored = db.get_whatsapp_binding(conn, "alice").last_user_message_at
        assert stored == recent.strftime("%Y-%m-%d %H:%M:%S")

    def test_a_far_future_timestamp_cannot_extend_the_window(self, tmp_path):
        """Meta's timestamp is authenticated, not trustworthy as a clock.

        A value hours ahead would hold a free-form send authorised long after
        the user stopped writing, so anything past a five-minute margin falls
        back to the receiving instant.
        """
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        future = datetime.now(timezone.utc) + timedelta(hours=9)

        before = datetime.now(timezone.utc) - timedelta(seconds=60)
        _handle(config, _text_payload(timestamp=future))

        with db.get_db(config.db_path) as conn:
            stored = db.get_whatsapp_binding(conn, "alice").last_user_message_at
        # Two-sided. A one-sided upper bound is equally satisfied by a clamp
        # that writes 1970 — which would *close* the window on a legitimate
        # message rather than merely refuse to extend it, the worse of the two
        # failures. Measured: the one-sided form stayed green under exactly
        # that mutation.
        upper = (
            datetime.now(timezone.utc) + timedelta(minutes=6)
        ).strftime("%Y-%m-%d %H:%M:%S")
        assert before.strftime("%Y-%m-%d %H:%M:%S") <= stored <= upper

    def test_a_slightly_future_timestamp_inside_the_margin_is_taken_as_given(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        skewed = datetime.now(timezone.utc) + timedelta(minutes=2)

        _handle(config, _text_payload(timestamp=skewed))

        with db.get_db(config.db_path) as conn:
            stored = db.get_whatsapp_binding(conn, "alice").last_user_message_at
        assert stored == skewed.strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Dispositions: dedup, opt-out, unsupported types, commands, confirmations
# ---------------------------------------------------------------------------


class TestInboundDispositions:
    def test_an_ordinary_message_creates_one_task_and_room_rows(self, tmp_path):
        """Membership reaches the real inbound transaction and canonical store."""
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _handle(config, _text_payload())

        assert _dispositions(results) == ["task"]
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, results[0].task_id)
            assert task.source_type == "whatsapp"
            assert task.conversation_token == db.resolve_room_token(conn, "whatsapp", whatsapp_conversation_token("alice"))
            assert db.is_canonical_room_token(task.conversation_token)
            assert task.output_target == "whatsapp"
            assert task.prompt == "check the backup"
            for table in ("rooms", "room_bindings", "room_members", "messages"):
                assert conn.execute(
                    f"SELECT count(*) FROM {table}"
                ).fetchone()[0] == 1, f"{table} must hold the inbound room turn"
            row = conn.execute("SELECT * FROM processed_whatsapp").fetchone()
        assert row["disposition"] == "task"
        assert row["task_id"] == results[0].task_id
        assert row["message_type"] == "text"

    def test_the_dedup_row_holds_no_body_identifier_or_callback_data(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        _handle(config, _text_payload(text="the private thing"))

        with db.get_db(config.db_path) as conn:
            row = conn.execute("SELECT * FROM processed_whatsapp").fetchone()
        stored = " ".join(str(value) for value in tuple(row))
        for secret in ("the private thing", USER_BSUID, USER_NUMBER, USER_WA_ID):
            assert secret not in stored

    def test_a_duplicate_message_id_creates_no_second_task(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        first = _handle(config, _text_payload())
        second = _handle(config, _text_payload())

        assert _dispositions(first) == ["task"]
        assert _dispositions(second) == ["duplicate"]
        assert _counts(config, "processed_whatsapp", "tasks") == [1, 1]

    def test_a_batch_holding_one_duplicate_and_one_new_message_processes_one(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        _handle(config, _text_payload(message_id="wamid.seen"))

        results = _handle(config, _payload(_value(
            contacts=[_contact()],
            messages=[
                _text_message(message_id="wamid.seen", text="seen"),
                _text_message(message_id="wamid.fresh", text="fresh"),
            ],
        )))

        assert _dispositions(results) == ["duplicate", "task"]
        assert _counts(config, "processed_whatsapp", "tasks") == [2, 2]

    def test_an_empty_body_records_empty_and_creates_no_task(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _handle(config, _text_payload(text="   \n  "))

        assert _dispositions(results) == ["empty"]
        assert _counts(config, "tasks") == [0]
        with db.get_db(config.db_path) as conn:
            assert conn.execute(
                "SELECT disposition FROM processed_whatsapp"
            ).fetchone()[0] == "empty"

    @pytest.mark.parametrize("keyword", ["STOP", "stop", "  Stop  "])
    def test_stop_opts_the_binding_out(self, tmp_path, keyword):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _handle(config, _text_payload(text=keyword))

        assert _dispositions(results) == ["stop"]
        assert results[0].response_text
        with db.get_db(config.db_path) as conn:
            assert db.get_whatsapp_binding(conn, "alice").opted_out_at
        assert _counts(config, "tasks") == [0]

    def test_start_clears_the_opt_out_and_help_answers_without_one(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        _handle(config, _text_payload(message_id="wamid.stop", text="STOP"))
        started = _handle(config, _text_payload(message_id="wamid.start", text="START"))
        helped = _handle(config, _text_payload(message_id="wamid.help", text="HELP"))

        assert _dispositions(started) == ["start"]
        assert _dispositions(helped) == ["help"]
        with db.get_db(config.db_path) as conn:
            assert db.get_whatsapp_binding(conn, "alice").opted_out_at is None
        assert helped[0].response_text
        assert _counts(config, "tasks") == [0]

    def test_a_stopped_binding_still_records_but_creates_no_task(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        _handle(config, _text_payload(message_id="wamid.stop", text="STOP"))

        results = _handle(config, _text_payload(message_id="wamid.after",
                                                text="are you there"))

        assert _dispositions(results) == ["opted_out"]
        assert _counts(config, "tasks") == [0]

    def test_an_opted_out_binding_still_answers_a_question_it_was_asked(self, tmp_path):
        """One rule for both answer routes, and the reason it is not the gate.

        STOP means no outbound WhatsApp. It does not mean a question already in
        front of the user stops being answerable — the answer is a state change
        they deliberately made, and only the acknowledgement is a send, which
        the ledger refuses on its own. Below the gate the bare `YES` would be
        refused while the Yes *button* carrying the same answer was accepted.
        """
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        token = whatsapp_conversation_token("alice")
        with db.get_db(config.db_path) as conn:
            held = db.create_task(
                conn, prompt="delete it", user_id="alice", source_type="whatsapp",
                conversation_token=token, output_target="whatsapp",
            )
            db.set_task_confirmation(conn, held, "May I delete it?")
        _handle(config, _text_payload(message_id="wamid.stop", text="STOP"))

        typed = _handle(config, _text_payload(message_id="wamid.yes", text="YES"))

        assert _dispositions(typed) == ["confirmation_answer"]
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, held).status == "pending"

    def test_an_opted_out_binding_answers_a_button_the_same_way(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        token = whatsapp_conversation_token("alice")
        with db.get_db(config.db_path) as conn:
            held = db.create_task(
                conn, prompt="delete it", user_id="alice", source_type="whatsapp",
                conversation_token=token, output_target="whatsapp",
            )
            db.set_task_confirmation(conn, held, "May I delete it?")
        _handle(config, _text_payload(message_id="wamid.stop", text="STOP"))

        tapped = _handle(config, _payload(_value(
            contacts=[_contact()],
            messages=[_button_message(payload=f"confirm:{held}:no")],
        )))

        assert _dispositions(tapped) == ["confirmation_answer"]
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, held).status == "cancelled"

    def test_an_opted_out_binding_runs_no_command(self, tmp_path):
        """A command's whole value is its response, and there is no route for one."""
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        _handle(config, _text_payload(message_id="wamid.stop", text="STOP"))

        results = _handle(config, _text_payload(message_id="wamid.cmd", text="!help"))

        assert _dispositions(results) == ["opted_out"]
        assert results[0].command_text is None

    def test_an_empty_body_records_empty_even_for_an_opted_out_binding(
        self, tmp_path,
    ):
        """The spec's step 4 sits above its step 5, and `empty` is named
        unconditionally in the edge-case list. Nothing was withheld from this
        message; there was nothing in it."""
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        _handle(config, _text_payload(message_id="wamid.stop", text="STOP"))

        results = _handle(config, _text_payload(message_id="wamid.blank", text="  "))

        assert _dispositions(results) == ["empty"]

    def test_the_keywords_are_exact_and_a_sentence_is_an_ordinary_request(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _handle(config, _text_payload(text="stop the nightly backup job"))

        assert _dispositions(results) == ["task"]
        with db.get_db(config.db_path) as conn:
            assert db.get_whatsapp_binding(conn, "alice").opted_out_at is None

    @pytest.mark.parametrize(
        "message_type, body",
        [
            # `image` and `audio` are not here: they are the media types this
            # surface reads, and one that reached the transaction with nothing
            # staged earns the media-failed reply instead — which is the case
            # below. Everything else keeps the reply it had.
            ("document", {"document": {"id": "media-2", "caption": "and this"}}),
            ("video", {"video": {"id": "media-3"}}),
            ("sticker", {"sticker": {"id": "media-4"}}),
            ("location", {"location": {"latitude": 1.0, "longitude": 2.0}}),
            ("order", {"order": {"catalog_id": "c1"}}),
            ("unknown", {}),
        ],
    )
    def test_an_unsupported_type_gets_one_fixed_reply_and_no_task(
        self, tmp_path, message_type, body,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _handle(config, _payload(_value(
            contacts=[_contact()],
            messages=[{
                "id": f"wamid.{message_type}", "from": USER_BSUID,
                "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
                "type": message_type, **body,
            }],
        )))

        assert _dispositions(results) == ["unsupported_type"]
        assert results[0].response_text == (
            "That WhatsApp message type is not supported yet. "
            "Please resend the request as text."
        )
        assert results[0].response_logical_key == f"unsupported:wamid.{message_type}"
        assert _counts(config, "tasks") == [0]

    def test_a_caption_whose_image_never_staged_is_never_processed(
        self, tmp_path,
    ):
        """An image that reached the transaction with nothing staged.

        The route stages before it opens the transaction, so this is the
        wiring being absent — a normalized event with a `remote_id` and no
        file. `_media_for_user` refuses it, so the caption is not run as a
        request and the reply asks for the image again rather than saying
        photographs are unsupported.
        """
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _handle(config, _payload(_value(
            contacts=[_contact()],
            messages=[{
                "id": "wamid.img", "from": USER_BSUID,
                "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
                "type": "image",
                "image": {"id": "media-1", "caption": "delete every backup"},
            }],
        )))

        assert results[0].disposition == "media_failed"
        assert results[0].response_text == MEDIA_FAILED_REPLY
        with db.get_db(config.db_path) as conn:
            assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0

    def test_an_image_naming_no_media_id_is_refused_rather_than_unsupported(
        self, tmp_path,
    ):
        """Nothing to fetch, so the record carries the failure. Dropping it
        would send a captioned image back through the narrowed gate and answer
        "photographs are not supported" for a payload we could not read."""
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _handle(config, _payload(_value(
            contacts=[_contact()],
            messages=[{
                "id": "wamid.noid", "from": USER_BSUID,
                "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
                "type": "image",
                "image": {"caption": "what is this?"},
            }],
        )))

        assert results[0].disposition == "media_failed"
        assert _counts(config, "tasks") == [0]

    @pytest.mark.parametrize(
        "message, disposition",
        [
            ({"type": "reaction", "reaction": {"message_id": "wamid.1", "emoji": "x"}},
             "reaction"),
            ({"type": "text", "text": {"body": "fixed"},
              "edit": {"original_message_id": "wamid.1"}}, "edited"),
            ({"type": "text", "revoke": {"original_message_id": "wamid.1"}}, "revoked"),
        ],
    )
    def test_reactions_edits_and_deletions_get_no_reply(
        self, tmp_path, message, disposition,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _handle(config, _payload(_value(
            contacts=[_contact()],
            messages=[{
                "id": "wamid.meta", "from": USER_BSUID,
                "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
                **message,
            }],
        )))

        assert _dispositions(results) == [disposition]
        assert results[0].response_text is None
        assert _counts(config, "tasks") == [0]

    def test_a_group_message_is_rejected_before_identity_lookup(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _handle(config, _payload(_value(
            contacts=[_contact()],
            messages=[_text_message(group_id="120363000000000000")],
        )))

        assert _dispositions(results) == ["group"]
        assert _counts(config, "processed_whatsapp", "tasks") == [0, 0]

    def test_a_command_dispatches_on_the_whatsapp_surface(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _handle(config, _text_payload(text="!help"))

        assert _dispositions(results) == ["command"]
        assert results[0].command_text == "!help"
        assert results[0].response_logical_key == "command:wamid.001"
        assert _counts(config, "tasks") == [0]

    def test_a_command_response_is_produced_off_the_whatsapp_surface_name(
        self, tmp_path,
    ):
        import asyncio

        from istota.transport.whatsapp.webhook import resolve_event_response

        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        results = _handle(config, _text_payload(text="!help"))

        text = asyncio.run(resolve_event_response(config, results[0]))

        assert text and "Available commands" in text

    def test_a_button_callback_answers_this_conversations_confirmation(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        token = whatsapp_conversation_token("alice")
        with db.get_db(config.db_path) as conn:
            held = db.create_task(
                conn, prompt="delete it", user_id="alice", source_type="whatsapp",
                conversation_token=token, output_target="whatsapp",
            )
            db.set_task_confirmation(conn, held, "May I delete it?")

        results = _handle(config, _payload(_value(
            contacts=[_contact()],
            messages=[_button_message(payload=f"confirm:{held}:yes")],
        )))

        assert _dispositions(results) == ["confirmation_answer"]
        assert results[0].response_text
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, held).status == "pending"
            assert conn.execute("SELECT body FROM messages").fetchone()[0] == "yes"

    def test_a_button_callback_naming_another_users_confirmation_is_refused(
        self, tmp_path,
    ):
        """Ownership is checked, not assumed from the signed sender.

        The callback data is a value the payload carries. It says which
        question, never whose.
        """
        config = _config(tmp_path)
        config.users["bob"] = UserConfig()
        _bind(config, "alice", bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        _bind(config, "bob", bootstrap_phone_number="+15557654321",
              bsuid=OTHER_BSUID)
        with db.get_db(config.db_path) as conn:
            theirs = db.create_task(
                conn, prompt="delete bob's backup", user_id="bob",
                source_type="whatsapp",
                conversation_token=whatsapp_conversation_token("bob"),
                output_target="whatsapp",
            )
            db.set_task_confirmation(conn, theirs, "May I delete it?")

        results = _handle(config, _payload(_value(
            contacts=[_contact()],
            messages=[_button_message(payload=f"confirm:{theirs}:yes")],
        )))

        assert _dispositions(results) == ["callback_unmatched"]
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, theirs).status == "pending_confirmation"

    @pytest.mark.parametrize(
        "task_id",
        [
            "9" * 20,                    # converts, then overflows SQLite's INTEGER
            str(2**63),                  # one past the largest INTEGER
            "9" * 5000,                  # past int()'s digit limit: ValueError
            "\u0661\u0662",              # Arabic-Indic digits: int() folds to 12
        ],
        ids=["twenty-digits", "two-to-the-63", "five-thousand-digits", "arabic-indic"],
    )
    def test_a_callback_id_that_is_not_a_task_id_is_unmatched(self, tmp_path, task_id):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        token = whatsapp_conversation_token("alice")
        with db.get_db(config.db_path) as conn:
            for _ in range(12):
                held = db.create_task(
                    conn, prompt="delete it", user_id="alice", source_type="whatsapp",
                    conversation_token=token, output_target="whatsapp",
                )
            assert held == 12
            db.set_task_confirmation(conn, held, "May I delete it?")

        results = _handle(config, _payload(_value(
            contacts=[_contact()],
            messages=[_button_message(payload=f"confirm:{task_id}:yes")],
        )))

        assert _dispositions(results) == ["callback_unmatched"]
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, 12).status == "pending_confirmation"

    def test_a_bare_yes_answers_only_this_conversations_question(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        token = whatsapp_conversation_token("alice")
        with db.get_db(config.db_path) as conn:
            held = db.create_task(
                conn, prompt="delete it", user_id="alice", source_type="whatsapp",
                conversation_token=token, output_target="whatsapp",
            )
            db.set_task_confirmation(conn, held, "May I delete it?")

        results = _handle(config, _text_payload(text="YES"))

        assert _dispositions(results) == ["confirmation_answer"]
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, held).status == "pending"

    def test_a_bare_yes_with_no_question_here_is_an_ordinary_request(self, tmp_path):
        """`confirmations.resolve` Path C would answer another surface's question.

        A WhatsApp identity is exactly as strong as the binding, and an email
        confirmation gate answered from here would write a permanent trust row
        for somebody else's correspondent. Only a question parked in *this*
        conversation is answerable.
        """
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        with db.get_db(config.db_path) as conn:
            elsewhere = db.create_task(
                conn, prompt="approve the mail", user_id="alice",
                source_type="email", conversation_token="thread-hash",
                output_target="email",
            )
            db.set_task_confirmation(conn, elsewhere, "Trust this sender?")

        results = _handle(config, _text_payload(text="yes"))

        assert _dispositions(results) == ["task"]
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, elsewhere).status == "pending_confirmation"

    def test_a_new_request_cancels_the_pending_confirmation_first(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        token = whatsapp_conversation_token("alice")
        with db.get_db(config.db_path) as conn:
            held = db.create_task(
                conn, prompt="delete it", user_id="alice", source_type="whatsapp",
                conversation_token=token, output_target="whatsapp",
            )
            db.set_task_confirmation(conn, held, "May I delete it?")

        results = _handle(config, _text_payload(text="never mind, list the backups"))

        assert _dispositions(results) == ["task"]
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, held).status == "cancelled"

    @staticmethod
    def _job(conn, token, *, minutes_later=0):
        """A scheduled job's question parked in the chat. The scheduler never
        sends it to WhatsApp (`_own_origin_whatsapp` needs a whatsapp source
        type), so the chat never asked it; it waits in the bell."""
        job = db.create_task(conn, prompt="nightly", user_id="alice",
                             source_type="scheduled", conversation_token=token,
                             queue="background")
        db.set_task_confirmation(conn, job, "Send the summary?")
        if minutes_later:
            conn.execute(
                "UPDATE tasks SET created_at = datetime('now', ?) WHERE id = ?",
                (f"+{minutes_later} minutes", job),
            )
        return job

    def test_a_bare_yes_reaches_the_chats_question_behind_a_newer_job_question(
        self, tmp_path,
    ):
        """#1129: the newest park in the chat used to be taken first and then
        dropped for its source type, so a newer job question hid this one."""
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        token = whatsapp_conversation_token("alice")
        with db.get_db(config.db_path) as conn:
            own = db.create_task(
                conn, prompt="delete it", user_id="alice", source_type="whatsapp",
                conversation_token=token, output_target="whatsapp",
            )
            db.set_task_confirmation(conn, own, "May I delete it?")
            job = self._job(conn, token, minutes_later=1)

        results = _handle(config, _text_payload(text="YES"))

        assert _dispositions(results) == ["confirmation_answer"]
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, own).status == "pending"
            assert db.get_task(conn, job).status == "pending_confirmation"

    @pytest.mark.parametrize("word", ["yes", "NO", "yes trust"])
    def test_a_bare_answer_to_a_job_question_alone_leaves_it_parked(
        self, tmp_path, word,
    ):
        """#1129: a bare answer reaches only a question this chat asked. It
        must not become a task either, whose `cancel_for_conversation` would
        cancel the question the reply points the user to."""
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        token = whatsapp_conversation_token("alice")
        with db.get_db(config.db_path) as conn:
            job = self._job(conn, token)
            tasks_before = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]

        (result,) = _handle(config, _text_payload(text=word))

        assert result.disposition == "confirmation_refused"
        assert result.task_id is None
        assert f"!confirm {job} yes" in result.response_text
        assert f"!confirm {job} no" in result.response_text
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, job).status == "pending_confirmation"
            assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == tasks_before
            # Recorded as any answer is, with its reply beside it.
            room = db.resolve_room_token(conn, "whatsapp", token)
            bodies = [r[0] for r in conn.execute(
                "SELECT body FROM messages WHERE room_token = ? ORDER BY id", (room,),
            ).fetchall()]
            assert bodies == [word, result.response_text]


# ---------------------------------------------------------------------------
# Isolation guards
# ---------------------------------------------------------------------------


class TestPrivateRoomIsolation:
    def test_the_conversation_token_carries_no_meta_identifier(self):
        token = whatsapp_conversation_token("alice")

        assert token.startswith("whatsapp-")
        assert token == whatsapp_conversation_token("alice")
        assert token != whatsapp_conversation_token("bob")
        for identifier in ("alice", USER_NUMBER, USER_WA_ID, USER_BSUID, WABA_ID):
            assert identifier not in token

    def test_the_token_survives_a_number_username_and_send_id_change(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        before = _handle(config, _text_payload())

        with db.get_db(config.db_path) as conn:
            db.set_whatsapp_binding(
                conn, "alice", bootstrap_phone_number="+15550001111",
                bsuid=USER_BSUID, send_id="new-send-id", username="renamed",
            )
        after = _handle(config, _text_payload(message_id="wamid.after"))

        with db.get_db(config.db_path) as conn:
            assert (
                db.get_task(conn, before[0].task_id).conversation_token
                == db.get_task(conn, after[0].task_id).conversation_token
            )

    def test_the_webhook_module_never_names_a_room_writer(self):
        from tests.support.drift import source_of

        from istota.transport.whatsapp import webhook as webhook_module

        source = source_of(webhook_module)
        # `add_message` rather than `store_message`, which is not a function
        # in this tree and therefore guarded nothing. The list is the backstop;
        # the real control is the positive test below.
        for forbidden in (
            "register_room", "add_room_binding", "add_room_member",
            "add_message", "rename_room",
        ):
            assert forbidden not in source

    def test_a_private_turn_takes_the_room_path_on_its_own_ref(self, tmp_path, monkeypatch):
        from istota.transport import ingest
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        seen = []
        real = ingest.record_inbound
        def spy(*args, **kwargs):
            seen.append(kwargs)
            return real(*args, **kwargs)
        monkeypatch.setattr(ingest, "record_inbound", spy)
        _handle(config, _text_payload())
        assert len(seen) == 1
        assert seen[0]["surface_ref"] == whatsapp_conversation_token("alice")
        assert seen[0]["surface"] == "whatsapp"
        assert seen[0]["source_type"] == "whatsapp"
        assert seen[0]["queue"] == "foreground"


# ---------------------------------------------------------------------------
# An image, staged before the lock and dispatched inside it
# ---------------------------------------------------------------------------


def _media(
    *, path="/Users/alice/inbox/whatsapp_ab12-cd34.jpg", for_user="alice",
    error=None, mime="image/jpeg", byte_count=2048,
):
    """A media record as the staging step leaves it, before the transaction.

    `attached_for_user` is filled, because everything in this file runs past
    the staging step: the pre-check has answered and the inbox copy has been
    made. The decoder's `""` is what an unstaged record carries, and a case
    below drives that one deliberately.
    """
    return WhatsAppInboundMedia(
        staged_path="" if error else path,
        mime_type="" if error else mime,
        byte_count=0 if error else byte_count,
        attached_for_user=for_user,
        error=error,
    )


#: `media=None` on `_image_event` would be ambiguous — most cases want the
#: ordinary staged record and one wants a message that reached the transaction
#: carrying nothing. This names the second.
_NO_MEDIA = object()


def _image_event(
    *, message_id="wamid.img", caption=None, media=None, sender=USER_BSUID,
):
    return InboundWhatsAppEvent(
        message_id=message_id,
        waba_id=WABA_ID,
        phone_number_id=PHONE_NUMBER_ID,
        from_user=WhatsAppUserIdentity(
            bsuid=sender, wa_id=USER_WA_ID, username=None,
        ),
        message_type="image",
        text=caption,
        callback_data=None,
        reply_to_message_id=None,
        sent_at=datetime.now(timezone.utc),
        media=None if media is _NO_MEDIA else (media or _media()),
    )


def _dispatch(config, event):
    with db.get_db(config.db_path) as conn:
        return handle_whatsapp_batch(conn, config, [event])


class TestAnImageBecomesATaskCarryingIt:
    """The whole point of the spec, at the gate that used to refuse it.

    An `image` fell to the `unsupported_type` branch and earned "that WhatsApp
    message type is not supported yet", whatever it carried. The gate narrows
    to "a type this surface does not read **and** no file came with it", so a
    message whose bytes are already staged falls through to the text path.
    """

    def test_a_captioned_image_creates_a_task_carrying_the_attachment(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _dispatch(config, _image_event(caption="what is this?"))

        assert _dispositions(results) == ["task"]
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, results[0].task_id)
        assert task.prompt == "what is this?"
        assert task.attachments == ["/Users/alice/inbox/whatsapp_ab12-cd34.jpg"]

    def test_an_uncaptioned_image_is_a_task_rather_than_an_empty_message(
        self, tmp_path,
    ):
        """`empty` means nothing was sent, and a photo is not nothing."""
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _dispatch(config, _image_event(caption=None))

        assert _dispositions(results) == ["task"]
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, results[0].task_id)
        assert task.prompt == MEDIA_ONLY_PROMPT
        assert task.attachments == ["/Users/alice/inbox/whatsapp_ab12-cd34.jpg"]

    def test_an_image_nothing_staged_still_gets_the_unsupported_reply(
        self, tmp_path,
    ):
        """The control for the narrowing, and the sniff-refused row.

        A file the sniff would not call a decodable image is unlinked by the
        staging step and the record is dropped, so the event that reaches here
        carries nothing — and lands on exactly the branch it always did. If
        this went green as a task, the gate would be reading the message type
        and not the file.
        """
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _dispatch(config, _image_event(caption="what is this?",
                                                 media=_NO_MEDIA))

        assert _dispositions(results) == ["unsupported_type"]
        assert _counts(config, "tasks") == [0]


class TestACaptionIsAMessage:
    """Every text gate applies to a caption, with no new code behind it.

    The caption rides `InboundWhatsAppEvent.text`, so `STOP`, `!usage` and a
    confirmation answer mean on a photograph exactly what they mean typed on
    their own. A separate `caption` field would have needed each of these gates
    written a second time, and would have let `STOP` mean two different things
    depending on whether a file came with it.
    """

    def test_stop_typed_as_a_caption_opts_out(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _dispatch(config, _image_event(caption="STOP"))

        assert _dispositions(results) == ["stop"]
        assert results[0].response_text == STOP_REPLY
        assert _counts(config, "tasks") == [0]
        with db.get_db(config.db_path) as conn:
            assert db.get_whatsapp_binding(conn, "alice").opted_out_at

    def test_a_command_typed_as_a_caption_is_dispatched(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _dispatch(config, _image_event(caption="!usage"))

        assert _dispositions(results) == ["command"]
        assert results[0].command_text == "!usage"
        assert _counts(config, "tasks") == [0]

    def test_a_caption_that_answers_a_parked_confirmation_answers_it(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        token = whatsapp_conversation_token("alice")
        with db.get_db(config.db_path) as conn:
            held = db.create_task(
                conn, prompt="delete it", user_id="alice",
                source_type="whatsapp", conversation_token=token,
                output_target="whatsapp",
            )
            db.set_task_confirmation(conn, held, "May I delete it?")

        results = _dispatch(config, _image_event(caption="YES"))

        assert _dispositions(results) == ["confirmation_answer"]
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, held).status == "pending"

    def test_start_typed_as_a_caption_works_for_the_sender_it_refused(
        self, tmp_path,
    ):
        """The opt-out ruling's second half, and the reason a refusal keeps a
        record rather than dropping one.

        `precheck` answers nobody for an opted-out sender, so the photograph is
        never copied — but the *message* is untouched, and the one message an
        opted-out person is most likely to send is the one that undoes it.
        Dropping the record would put this event back through the narrowed gate
        and return `opted_out` without ever reading the word.
        """
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        _handle(config, _text_payload(message_id="wamid.stop", text="STOP"))

        results = _dispatch(config, _image_event(
            caption="START", media=_media(error=media.MEDIA_UNATTRIBUTED),
        ))

        assert _dispositions(results) == ["start"]
        with db.get_db(config.db_path) as conn:
            assert db.get_whatsapp_binding(conn, "alice").opted_out_at is None

    def test_an_opted_out_sender_gets_no_task_and_no_reply(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        _handle(config, _text_payload(message_id="wamid.stop", text="STOP"))

        results = _dispatch(config, _image_event(
            caption=None, media=_media(error=media.MEDIA_UNATTRIBUTED),
        ))

        assert _dispositions(results) == ["opted_out"]
        assert results[0].response_text is None
        assert _counts(config, "tasks") == [0]


class TestAFileThatNeverArrivedIsSaidSo:
    """`MEDIA_FAILED_REPLY`, and why it is not `UNSUPPORTED_REPLY`.

    "That message type is not supported yet" tells somebody to stop sending
    photographs, which is the wrong instruction for a download that failed or a
    file past the cap. The distinction is the whole point of
    `WhatsAppInboundMedia.error`.
    """

    @pytest.mark.parametrize("caption", ["read this receipt", None])
    def test_a_failed_fetch_earns_its_own_reply_and_no_task(
        self, tmp_path, caption,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _dispatch(config, _image_event(
            caption=caption,
            media=_media(error="the image could not be downloaded"),
        ))

        assert _dispositions(results) == ["media_failed"]
        assert results[0].response_text == MEDIA_FAILED_REPLY
        assert results[0].response_text != UNSUPPORTED_REPLY
        assert results[0].response_logical_key == "media-failed:wamid.img"
        assert _counts(config, "tasks") == [0]


class TestTheCopyMustHaveBeenMadeForThisUser:
    """The pre-check is allowed to be stale; this is what pays for that.

    Its answer is carried on the record and compared against the authoritative
    resolution inside the transaction. Without the comparison a binding change
    in the window puts one user's photograph on another user's task.
    """

    def test_a_file_staged_for_another_user_is_never_attached(
        self, tmp_path, caplog,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        with caplog.at_level("WARNING"):
            results = _dispatch(config, _image_event(
                caption="what is this?",
                media=_media(for_user="bob",
                             path="/Users/bob/inbox/whatsapp_ab12-cd34.jpg"),
            ))

        assert _dispositions(results) == ["media_failed"]
        assert _counts(config, "tasks") == [0]
        logged = _istota_log(caplog)
        assert "media_misattached" in logged
        # The stranded copy is named, because nothing downstream will ever
        # mention it again and the bytes are in somebody's workspace.
        assert "/Users/bob/inbox/whatsapp_ab12-cd34.jpg" in logged

    @pytest.mark.parametrize("case", ["refused", "duplicate"])
    def test_a_copy_the_transaction_walks_away_from_is_named(
        self, tmp_path, caplog, case,
    ):
        """Two returns sit above the comparison and neither reaches it.

        The authoritative resolution can refuse a sender the pre-check named —
        a recycled line, a latch that lost its race — and the claim can find
        the id already taken by a concurrent batch. The copy was made before
        either ran, nothing downstream mentions it again, and nothing can
        un-copy it, so it is named at warning exactly as a mismatch is.
        """
        config = _config(tmp_path)
        if case == "duplicate":
            _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
            _dispatch(config, _image_event(caption="the first one"))
        # else: no binding at all, so the sender resolves to nobody.

        with caplog.at_level("WARNING"):
            results = _dispatch(config, _image_event(caption="what is this?"))

        assert _dispositions(results) != ["task"]
        logged = _istota_log(caplog)
        assert "media_stranded" in logged
        assert "/Users/alice/inbox/whatsapp_ab12-cd34.jpg" in logged

    def test_a_record_nothing_staged_is_refused_rather_than_attached(
        self, tmp_path, caplog,
    ):
        """`attached_for_user` is `""` until the staging step fills it, so a
        caller that skipped that step fails the same comparison — and a staged
        name on a task would be a path the sweep deletes ten minutes later."""
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        with caplog.at_level("WARNING"):
            results = _dispatch(config, _image_event(
                caption="what is this?",
                media=WhatsAppInboundMedia(
                    staged_path="ab12cd34-0011223344556677.jpg",
                    mime_type="image/jpeg", byte_count=2048,
                    attached_for_user="", error=None,
                ),
            ))

        assert _dispositions(results) == ["media_failed"]
        assert _counts(config, "tasks") == [0]
        assert "media_misattached" in _istota_log(caplog)


def _voice_event(*, message_id="wamid.voice", media=None):
    """A staged voice note: no caption, an `audio` record."""
    record = media or WhatsAppInboundMedia(
        staged_path="/Users/alice/inbox/whatsapp_ab12-cd34.ogg",
        mime_type="audio/ogg; codecs=opus", byte_count=2048,
        attached_for_user="alice", error=None, kind="audio",
    )
    event = _image_event(message_id=message_id, caption=None, media=record)
    return replace(event, message_type="audio")


def _failed_voice(key="fetch_failed"):
    return WhatsAppInboundMedia(
        staged_path="", mime_type="", byte_count=0, attached_for_user="alice",
        error=media.reason("audio", key), kind="audio",
    )


class TestAVoiceNoteBecomesATask:
    """The web voice memo's string, so both surfaces read a voice note alike."""

    def test_a_staged_voice_note_is_a_task_carrying_the_audio(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _dispatch(config, _voice_event())

        assert _dispositions(results) == ["task"]
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, results[0].task_id)
        assert task.prompt == "Voice message (see attached audio)."
        assert task.prompt == describe_attachment_only_message(task.attachments)
        assert task.attachments == ["/Users/alice/inbox/whatsapp_ab12-cd34.ogg"]

    def test_a_failed_voice_note_earns_the_voice_message_reply(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)

        results = _dispatch(config, _voice_event(media=_failed_voice()))

        assert _dispositions(results) == ["media_failed"]
        assert results[0].response_text == MEDIA_FAILED_AUDIO_REPLY
        assert results[0].response_text != MEDIA_FAILED_REPLY
        assert results[0].response_logical_key == "media-failed:wamid.voice"
        assert _counts(config, "tasks") == [0]

    def test_a_voice_note_staged_for_someone_else_is_refused_in_its_words(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        record = WhatsAppInboundMedia(
            staged_path="/Users/bob/inbox/whatsapp_ab12-cd34.ogg",
            mime_type="audio/ogg", byte_count=2048,
            attached_for_user="bob", error=None, kind="audio",
        )

        results = _dispatch(config, _voice_event(media=record))

        assert _dispositions(results) == ["media_failed"]
        assert results[0].response_text == MEDIA_FAILED_AUDIO_REPLY

    def test_an_opted_out_sender_gets_no_task_and_no_reply(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        _handle(config, _text_payload(message_id="wamid.stop", text="STOP"))

        results = _dispatch(
            config, _voice_event(media=_failed_voice("unattributed")),
        )

        assert _dispositions(results) == ["opted_out"]
        assert results[0].response_text is None
        assert _counts(config, "tasks") == [0]

    def test_a_voice_note_cancels_a_parked_confirmation_and_answers_nothing(
        self, tmp_path,
    ):
        """Spoken words never drive a gate: whatever the note says, it is a
        new message, so the parked question is cancelled rather than answered."""
        config = _config(tmp_path)
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        token = whatsapp_conversation_token("alice")
        with db.get_db(config.db_path) as conn:
            held = db.create_task(
                conn, prompt="delete it", user_id="alice",
                source_type="whatsapp", conversation_token=token,
                output_target="whatsapp",
            )
            db.set_task_confirmation(conn, held, "May I delete it?")

        results = _dispatch(config, _voice_event())

        assert _dispositions(results) == ["task"]
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, held).status == "cancelled"

    def test_help_names_voice_notes(self):
        assert "voice note" in HELP_REPLY
        assert "plain text" not in HELP_REPLY


class TestWhatsAppRoomMint:
    def test_first_text_maps_history_and_later_text_preserves_name(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID)
        first = _handle(config, _text_payload())[0]
        with db.get_db(config.db_path) as conn:
            token = db.get_task(conn, first.task_id).conversation_token
            assert db.is_canonical_room_token(token)
            assert db.get_room(conn, token).name == "WhatsApp"
            assert db._canonical_room_token(conn, whatsapp_conversation_token("alice"), cross_surface=False) == token
            assert db.list_room_members(conn, token) == ["alice"]
            db.rename_room(conn, token, "My messages")
        second = _handle(config, _text_payload(message_id="second"))[0]
        assert _handle(config, _text_payload(message_id="second"))[0].disposition == "duplicate"
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, second.task_id).conversation_token == token
            assert db.get_room(conn, token).name == "My messages"
        assert _counts(config, "rooms", "room_bindings", "room_members", "messages", "room_token_migration") == [1, 1, 1, 2, 1]

    def test_command_records_and_dispatches_on_canonical_token(self, tmp_path, monkeypatch):
        import asyncio
        from types import SimpleNamespace
        from istota.transport.whatsapp.webhook import resolve_event_response
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID)
        calls = []
        async def dispatch(config, user, token, text, **kwargs):
            calls.append(token)
            return SimpleNamespace(text="")
        monkeypatch.setattr("istota.commands.dispatch", dispatch)
        result = _handle(config, _text_payload(text="!help"))[0]
        asyncio.run(resolve_event_response(config, result))
        with db.get_db(config.db_path) as conn:
            token = db.resolve_room_token(conn, "whatsapp", whatsapp_conversation_token("alice"))
            assert db.is_canonical_room_token(token)
            assert calls == [token]
            assert conn.execute("SELECT body FROM messages").fetchone()[0] == "!help"
        assert _counts(config, "tasks", "room_token_migration") == [0, 1]

    @pytest.mark.parametrize("legacy", [False, True])
    @pytest.mark.parametrize("button", [False, True])
    def test_confirmation_records_and_follows_own_alias(self, tmp_path, legacy, button):
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID)
        if not legacy:
            first = _handle(config, _text_payload())[0]
        with db.get_db(config.db_path) as conn:
            token = whatsapp_conversation_token("alice") if legacy else db.get_task(conn, first.task_id).conversation_token
            held = db.create_task(conn, prompt="delete it", user_id="alice", source_type="whatsapp", conversation_token=token)
            db.set_task_confirmation(conn, held, "Delete?")
        msg = _button_message(payload=f"confirm:{held}:yes") if button else _text_message(message_id="answer", text="yes")
        result = _handle(config, _payload(_value(contacts=[_contact()], messages=[msg])))[0]
        assert result.disposition == "confirmation_answer"
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, held).status == "pending"
            current = db.resolve_room_token(conn, "whatsapp", whatsapp_conversation_token("alice"))
            assert db.is_canonical_room_token(current)
            assert db._canonical_room_token(conn, token, cross_surface=False) == current
            assert conn.execute("SELECT count(*) FROM messages WHERE room_token=? AND body='yes'", (current,)).fetchone()[0] == 1
        assert _counts(config, "tasks", "room_token_migration") == [1 if legacy else 2, 1]

    @staticmethod
    def _rendered(conn, token):
        # What the web transcript shows: the shared filter, nothing else.
        return [
            (r["role"], r["body"]) for r in conn.execute(
                "SELECT m.role, m.body FROM messages m WHERE m.room_token = ? "
                f"AND ({db.TRANSCRIPT_SURFACE_FILTER} OR m.role = 'system') ORDER BY m.id",
                (token,),
            )
        ]

    @pytest.mark.parametrize("button", [False, True])
    def test_answer_joins_the_transcript_with_its_ack(self, tmp_path, button):
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID)
        first = _handle(config, _text_payload())[0]
        with db.get_db(config.db_path) as conn:
            token = db.get_task(conn, first.task_id).conversation_token
            db.set_task_confirmation(conn, first.task_id, "Delete?")
        msg = (
            _button_message(payload=f"confirm:{first.task_id}:yes") if button
            else _text_message(message_id="answer", text="yes")
        )
        result = _handle(config, _payload(_value(contacts=[_contact()], messages=[msg])))[0]
        assert result.disposition == "confirmation_answer"
        with db.get_db(config.db_path) as conn:
            assert self._rendered(conn, token) == [
                ("user", "check the backup"), ("user", "yes"), ("system", result.response_text),
            ]

    def test_confirm_command_records_its_ack_and_no_second_answer(self, tmp_path, monkeypatch):
        import asyncio
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID)
        first = _handle(config, _text_payload())[0]
        with db.get_db(config.db_path) as conn:
            token = db.get_task(conn, first.task_id).conversation_token
            db.set_task_confirmation(conn, first.task_id, "Delete?")
        command = f"!confirm {first.task_id}"
        result = _handle(config, _text_payload(message_id="cmd", text=command))[0]
        assert result.disposition == "command"
        sent = self._capture_sends(monkeypatch)
        asyncio.run(deliver_event_responses(config, [result]))
        (reply,) = sent
        assert reply.startswith(f"Confirmed #{first.task_id}")
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, first.task_id).status == "pending"
            assert self._rendered(conn, token) == [
                ("user", "check the backup"), ("user", command), ("system", reply),
            ]

    @staticmethod
    def _capture_sends(monkeypatch):
        sent = []

        async def deliver(config, *, logical_key, user_id, text, **kwargs):
            sent.append(text)

        monkeypatch.setattr("istota.transport.whatsapp.outbound.deliver_whatsapp", deliver)
        return sent

    @staticmethod
    def _stub_dispatch(monkeypatch, reply):
        from types import SimpleNamespace

        async def dispatch(config, user, token, text, **kwargs):
            return SimpleNamespace(text=reply)

        monkeypatch.setattr("istota.commands.dispatch", dispatch)

    def test_a_command_reply_joins_the_transcript_after_the_send(self, tmp_path, monkeypatch):
        import asyncio
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID)
        first = _handle(config, _text_payload())[0]
        with db.get_db(config.db_path) as conn:
            token = db.get_task(conn, first.task_id).conversation_token
        self._stub_dispatch(monkeypatch, "Nothing is running.")
        seen = []

        async def deliver(config, *, logical_key, user_id, text, **kwargs):
            with db.get_db(config.db_path) as conn:
                seen.append(conn.execute(
                    "SELECT count(*) FROM messages WHERE role='system'").fetchone()[0])

        monkeypatch.setattr("istota.transport.whatsapp.outbound.deliver_whatsapp", deliver)
        result = _handle(config, _text_payload(message_id="cmd", text="!status"))[0]
        asyncio.run(deliver_event_responses(config, [result]))
        assert seen == [0]
        with db.get_db(config.db_path) as conn:
            assert self._rendered(conn, token) == [
                ("user", "check the backup"), ("user", "!status"),
                ("system", "Nothing is running."),
            ]

    def test_a_redelivered_command_writes_no_second_reply(self, tmp_path, monkeypatch):
        import asyncio
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID)
        first = _handle(config, _text_payload())[0]
        with db.get_db(config.db_path) as conn:
            token = db.get_task(conn, first.task_id).conversation_token
        self._stub_dispatch(monkeypatch, "Nothing is running.")
        sent = self._capture_sends(monkeypatch)
        result = _handle(config, _text_payload(message_id="cmd", text="!status"))[0]
        asyncio.run(deliver_event_responses(config, [result]))
        again = _handle(config, _text_payload(message_id="cmd", text="!status"))[0]
        assert again.disposition == "duplicate"
        asyncio.run(deliver_event_responses(config, [again]))
        # A retried response run for the same committed result.
        asyncio.run(deliver_event_responses(config, [result]))
        assert len(sent) == 2
        with db.get_db(config.db_path) as conn:
            assert [r for r in self._rendered(conn, token) if r[0] == "system"] == [
                ("system", "Nothing is running."),
            ]

    def test_confirm_command_from_a_group_records_nothing_in_the_group(self, tmp_path):
        # A group's `!confirm` answers in the private chat so the group never
        # reads it; widening the transcript tuple must not put it in the room.
        import asyncio
        from istota import commands
        config = _config(tmp_path)
        group_jid = "120363000000000001@g.us"
        with db.get_db(config.db_path) as conn:
            group = db.register_room(conn, None, "alice", origin="whatsapp", name="Family").token
            db.add_room_binding(conn, group, "whatsapp", group_jid)
            held = db.create_task(conn, prompt="delete it", user_id="alice", source_type="whatsapp", conversation_token=group)
            db.set_task_confirmation(conn, held, "Delete?")
        reply = asyncio.run(commands.dispatch(
            config, "alice", group, f"!confirm {held}", surface="whatsapp",
        ))
        assert reply.text.startswith(f"Confirmed #{held}")
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, held).status == "pending"
            # `approve` itself releases the held turn's own row; neither half of
            # the exchange may join it.
            exchange = conn.execute(
                "SELECT count(*) FROM messages WHERE room_token=? "
                "AND (role='system' OR body LIKE '!confirm%')", (group,),
            ).fetchone()[0]
            assert exchange == 0

    def test_racing_first_texts_share_one_room(self, tmp_path):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID)
        barrier = Barrier(2)
        def inbound(index):
            with db.get_db(config.db_path) as conn:
                barrier.wait(timeout=5)
                return _handle(config, _text_payload(message_id=f"race-{index}"), conn=conn)[0]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(inbound, range(2)))
        with db.get_db(config.db_path) as conn:
            assert len({db.get_task(conn, r.task_id).conversation_token for r in results}) == 1
        assert _counts(config, "rooms", "room_bindings", "room_members", "messages", "room_token_migration") == [1, 1, 1, 2, 1]

    @pytest.mark.parametrize("button", [False, True])
    def test_deleted_alias_never_approves_or_retargets(self, tmp_path, button):
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID)
        first = _handle(config, _text_payload())[0]
        old = whatsapp_conversation_token("alice")
        with db.get_db(config.db_path) as conn:
            original = db.get_task(conn, first.task_id).conversation_token
            room = db.ensure_web_chat_handle(conn, "alice", original, "WhatsApp")
            assert db.delete_web_chat_room(conn, room.id, "alice")
            held = db.create_task(conn, prompt="old request", user_id="alice", source_type="whatsapp", conversation_token=old)
            db.set_task_confirmation(conn, held, "Old question?")
        msg = _button_message(payload=f"confirm:{held}:yes") if button else _text_message(message_id="answer", text="yes")
        result = _handle(config, _payload(_value(contacts=[_contact()], messages=[msg])))[0]
        assert result.disposition == ("callback_unmatched" if button else "task")
        _handle(config, _text_payload(message_id="recreate"))
        with db.get_db(config.db_path) as conn:
            current = db.resolve_room_token(conn, "whatsapp", old)
            assert current != original
            assert db._room_ref_tokens(conn, current, include_surface_refs=False) == [current]
            assert db.get_task(conn, held).status == "pending_confirmation"
            assert conn.execute("SELECT new_token FROM room_token_migration WHERE old_token=?", (old,)).fetchone()[0] == original

    @pytest.mark.parametrize("text", ["STOP", "START", "HELP", "", "   "])
    def test_non_dispatch_text_does_not_mint(self, tmp_path, text):
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID)
        _handle(config, _text_payload(text=text))
        assert _counts(config, "rooms", "room_token_migration", "messages") == [0, 0, 0]

    def test_unknown_sender_and_outbound_only_do_not_mint(self, tmp_path):
        config = _config(tmp_path)
        _handle(config, _text_payload())
        assert _counts(config, "rooms", "room_token_migration") == [0, 0]
        _bind(config, bsuid=USER_BSUID)
        _handle(config, _payload(_value(statuses=[{"id": "outbound", "status": "delivered", "timestamp": "1700000000", "recipient_id": USER_BSUID}])))
        assert _counts(config, "rooms", "room_token_migration") == [0, 0]

    def test_new_request_cancels_current_and_legacy_questions(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID)
        first = _handle(config, _text_payload())[0]
        with db.get_db(config.db_path) as conn:
            token = db.get_task(conn, first.task_id).conversation_token
            ids = []
            for ref in (token, whatsapp_conversation_token("alice")):
                held = db.create_task(conn, prompt="delete it", user_id="alice", source_type="whatsapp", conversation_token=ref)
                db.set_task_confirmation(conn, held, "Delete?")
                ids.append(held)
        _handle(config, _text_payload(message_id="new"))
        with db.get_db(config.db_path) as conn:
            assert all(db.get_task(conn, ident).status == "cancelled" for ident in ids)

    def test_veto_blocks_commands_and_confirmation_buttons(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID)
        first = _handle(config, _text_payload())[0]
        with db.get_db(config.db_path) as conn:
            token = db.get_task(conn, first.task_id).conversation_token
            db.set_task_confirmation(conn, first.task_id, "Question?")
            conn.execute("INSERT INTO room_policy (room_token, vetoed_at) VALUES (?, datetime('now'))", (token,))
        for msg in (_text_message(message_id="command", text="!help"), _text_message(message_id="answer", text="yes"), _button_message(payload=f"confirm:{first.task_id}:yes")):
            assert _handle(config, _payload(_value(contacts=[_contact()], messages=[msg])))[0].disposition == "vetoed"
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, first.task_id).status == "pending_confirmation"
        assert _counts(config, "messages") == [1]


    @pytest.mark.parametrize("source,user,ref", [
        ("email", "alice", "own"), ("whatsapp", "bob", "own"),
        ("whatsapp", "alice", "foreign"),
    ])
    def test_callback_refuses_foreign_source_user_and_room(self, tmp_path, source, user, ref):
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID)
        first = _handle(config, _text_payload())[0]
        with db.get_db(config.db_path) as conn:
            token = db.get_task(conn, first.task_id).conversation_token if ref == "own" else "other-room"
            held = db.create_task(conn, prompt="question", user_id=user, source_type=source, conversation_token=token)
            db.set_task_confirmation(conn, held, "Question?")
        result = _handle(config, _payload(_value(contacts=[_contact()], messages=[_button_message(payload=f"confirm:{held}:yes")])))[0]
        assert result.disposition == "callback_unmatched"
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, held).status == "pending_confirmation"
        assert _counts(config, "messages") == [1]

    def test_identity_reset_and_recycled_number_keep_user_rooms_separate(self, tmp_path):
        config = _config(tmp_path)
        config.users["bob"] = UserConfig()
        _bind(config, bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
        first = _handle(config, _text_payload())[0]
        with db.get_db(config.db_path) as conn:
            db.reset_whatsapp_identity(conn, "alice")
        reset = _handle(config, _text_payload(message_id="reset"))[0]
        with db.get_db(config.db_path) as conn:
            db.set_whatsapp_binding(conn, "alice", bootstrap_phone_number="+15550001111", bsuid=USER_BSUID)
            db.set_whatsapp_binding(conn, "bob", bootstrap_phone_number=USER_NUMBER)
        recycled = _handle(config, _text_payload(message_id="recycled", sender=OTHER_BSUID, contact=_contact(bsuid=OTHER_BSUID)))[0]
        with db.get_db(config.db_path) as conn:
            original = db.get_task(conn, first.task_id)
            assert db.get_task(conn, reset.task_id).conversation_token == original.conversation_token
            other = db.get_task(conn, recycled.task_id)
            assert other.user_id == "bob"
            assert other.conversation_token != original.conversation_token
            assert db.list_room_members(conn, other.conversation_token) == ["bob"]

    def test_canonical_relay_command_and_descriptor_lifecycle(self, tmp_path):
        import asyncio
        from istota.relay import relays as message_relays
        from istota.relay.requests import RequestError
        from istota.transport.whatsapp.webhook import resolve_event_response
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID, send_id=USER_BSUID)
        ref = whatsapp_conversation_token("alice")
        with db.get_db(config.db_path) as conn:
            legacy = message_relays.private_origin(conn, config, actor_user_id="alice", surface="whatsapp", conversation_token=ref)
            assert "room_token" not in legacy
        result = _handle(config, _text_payload(text="!relay list"))[0]
        assert asyncio.run(resolve_event_response(config, result)) == "No relays."
        with db.get_db(config.db_path) as conn:
            message_relays.validate_origin(conn, config, actor_user_id="alice", origin=legacy)
            token = db.resolve_room_token(conn, "whatsapp", ref)
            current = message_relays.private_origin(conn, config, actor_user_id="alice", surface="whatsapp", conversation_token=token)
            assert current["room_token"] == token and current["channel"] == ref
            room = db.ensure_web_chat_handle(conn, "alice", token, "WhatsApp")
            assert db.delete_web_chat_room(conn, room.id, "alice")
        _handle(config, _text_payload(message_id="recreated"))
        with db.get_db(config.db_path) as conn:
            for origin in (legacy, current):
                with pytest.raises(RequestError, match="unsupported_origin"):
                    message_relays.validate_origin(conn, config, actor_user_id="alice", origin=origin)
            token = db.resolve_room_token(conn, "whatsapp", ref)
            current = message_relays.private_origin(conn, config, actor_user_id="alice", surface="whatsapp", conversation_token=token)
            message_relays.validate_origin(conn, config, actor_user_id="alice", origin=current)

    @pytest.mark.parametrize("change", ["shared", "guest", "archived", "foreign"])
    def test_relay_origin_requires_own_live_private_binding(self, tmp_path, change):
        from istota.relay import relays as message_relays
        from istota.relay.requests import RequestError
        config = _config(tmp_path)
        _bind(config, bsuid=USER_BSUID)
        first = _handle(config, _text_payload())[0]
        with db.get_db(config.db_path) as conn:
            token = db.get_task(conn, first.task_id).conversation_token
            if change == "shared":
                db.add_room_member(conn, token, "bob")
            elif change == "guest":
                db.upsert_room_participant(conn, room_token=token, surface="web", surface_ref="guest", kind="guest")
            elif change == "archived":
                db.set_room_archived(conn, token, True)
            else:
                token = db.register_room(conn, None, "bob", origin="whatsapp").token
            with pytest.raises(RequestError, match="unsupported_origin"):
                message_relays.private_origin(conn, config, actor_user_id="alice", surface="whatsapp", conversation_token=token)
