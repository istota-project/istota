"""Outbound WhatsApp: rendering, the service window, the ledger, delivery state.

The shape mirrors `tests/test_sms_core.py`'s outbound half, because the two
surfaces make the same promise — one provider message per logical output, no
automatic resend, a failure reported off the failing surface. What differs is
what stands between a rendered answer and a Cloud API call: SMS asks only
whether the number is opted out, and WhatsApp asks whether Meta's 24-hour
customer service window is still open, because a send outside it either costs
money or is refused.

Three things every case here holds. Nothing sends twice: every ledger state but
an unclaimed `pending` refuses a second attempt, including the ambiguous
`unknown` a timeout leaves. Nothing reaches Meta before a row is committed
saying it is about to. And no failure is reported over WhatsApp — the one
surface that has just proved it cannot reach the user.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from istota import db
from istota.notifications import delivery as notifications
from istota.rooms import surfaces
from istota.config import (
    Config,
    UserConfig,
    WhatsAppTemplateConfig,
)

from .support.whatsapp_config import build_whatsapp_config
from istota.transport import Destination, make_registry
from istota.transport.routing import (
    origin_descriptor,
    parse_output_target,
    resolve_delivery_plan,
)
from istota.transport.whatsapp import (
    LOCAL_TERMINAL_STATES,
    WhatsAppTransport,
    message_fingerprint,
    whatsapp_conversation_token,
)
from istota.transport.whatsapp._types import (
    WhatsAppDeliveryEvent,
    WhatsAppSendFailure,
    WhatsAppSendRequest,
    WhatsAppSendResult,
)
from istota.transport.whatsapp.outbound import (
    SERVICE_WINDOW,
    attempt_limit,
    TEMPLATE_PARAMETER_LIMIT,
    WHATSAPP_INTERACTIVE_BODY_LIMIT,
    WHATSAPP_TEXT_LIMIT,
    apply_delivery_event,
    deliver_whatsapp,
    is_whatsapp_configured,
    quota_month,
    render_template_parameter,
    render_whatsapp,
    service_window_open,
    template_available,
)

WABA_ID = "123456789012345"
PHONE_NUMBER_ID = "223456789012345"
USER_NUMBER = "+15551234567"
USER_BSUID = "US.9876543210"
TRUNCATION_SUFFIX = "\n\n[Reply shortened. Send a narrower follow-up.]"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _config(tmp_path, **overrides) -> Config:
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "istota.db"
    db.init_db(path)
    fields = dict(
        enabled=True,
        waba_id=WABA_ID,
        phone_number_id=PHONE_NUMBER_ID,
        business_phone_number="+15551230000",
        access_token="wa-access-token",
        app_secret="wa-app-secret",
        verify_token="wa-verify-token",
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


def _sql_now(offset: timedelta = timedelta()) -> str:
    return (datetime.now(timezone.utc) + offset).strftime("%Y-%m-%d %H:%M:%S")


def _bind(config, user_id="alice", *, window: timedelta | None = timedelta(),
          **kwargs):
    """One enrolled binding whose service window is `window` old (open by default)."""
    fields = dict(bootstrap_phone_number=USER_NUMBER, bsuid=USER_BSUID)
    fields.update(kwargs)
    with db.get_db(config.db_path) as conn:
        binding = db.set_whatsapp_binding(conn, user_id, **fields)
        if not fields.get("send_id") and fields.get("bsuid"):
            conn.execute(
                "UPDATE whatsapp_user_bindings SET send_id = ? WHERE user_id = ?",
                (fields["bsuid"], user_id),
            )
        if window is not None:
            conn.execute(
                "UPDATE whatsapp_user_bindings SET last_user_message_at = ? "
                "WHERE user_id = ?",
                (_sql_now(-window), user_id),
            )
    return binding



def _fallback_key(task_id, question="I need your confirmation before deleting the file."):
    """The park's key when no bell row could be written: per task and question (#1097)."""
    import hashlib

    return f"confirmation-task:{task_id}:{hashlib.sha256(question.encode()).hexdigest()[:16]}"

class _FakeClient:
    """The one coarse fake, at the PyWa adapter boundary and nowhere else."""

    def __init__(self, outcome=None, *, on_send=None):
        self.requests: list[WhatsAppSendRequest] = []
        self.closed = 0
        self._outcome = outcome
        self._on_send = on_send

    async def send(self, request: WhatsAppSendRequest):
        self.requests.append(request)
        if self._on_send is not None:
            return await self._on_send(request) or self._default()
        return self._outcome if self._outcome is not None else self._default()

    def _default(self):
        # A fresh id per call, because `sent_whatsapp.meta_message_id` is
        # unique: a fake handing back one id for several sends settles every
        # send after the first as `unknown`, which reads as a product defect
        # in any case that sends more than once. The first call still returns
        # `wamid.sent.1`, which is what the single-send cases expect.
        return WhatsAppSendResult(f"wamid.sent.{len(self.requests)}")

    async def aclose(self) -> None:
        self.closed += 1


def _rows(config, logical_key=None):
    with db.get_db(config.db_path) as conn:
        if logical_key is None:
            return conn.execute(
                "SELECT * FROM sent_whatsapp ORDER BY id"
            ).fetchall()
        return conn.execute(
            "SELECT * FROM sent_whatsapp WHERE logical_key = ?", (logical_key,),
        ).fetchall()


def _alerts(config):
    with db.get_db(config.db_path) as conn:
        return conn.execute(
            "SELECT source, dedup_key, title FROM notifications ORDER BY id"
        ).fetchall()


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


class TestTheRenderer:
    def test_a_fence_loses_its_markers_and_keeps_its_text(self):
        rendered = render_whatsapp("Here:\n```python\nx = 1\n```\ndone")

        assert rendered == "Here:\nx = 1\ndone"

    def test_a_table_loses_its_rule_and_keeps_its_cells(self):
        rendered = render_whatsapp("| a | b |\n|---|---|\n| 1 | 2 |")

        assert rendered == "| a | b |\n| 1 | 2 |"

    def test_a_url_survives_intact(self):
        url = "https://example.com/path?a=1&b=2#frag"

        assert url in render_whatsapp(f"See {url} for more.")

    def test_a_double_underscore_inside_a_url_survives(self):
        """A secret link's token is URL-safe base64 and can hold `__`; the
        emphasis rewrite made it a different, dead token (#1270)."""
        url = "https://istota.example/istota/secret?token=abc-__def_x"

        assert url in render_whatsapp(f"Enter it here: {url} and __done__")
        assert render_whatsapp(f"**see** {url}").startswith("*see* ")

    def test_whatsapp_emphasis_markers_survive(self):
        # WhatsApp's own vocabulary is single `*` and `_`. Stripping them, as
        # the SMS renderer does, would take formatting the recipient actually
        # sees rendered.
        assert render_whatsapp("*bold* and _italic_") == "*bold* and _italic_"

    def test_markdown_strong_becomes_whatsapp_bold(self):
        # `**bold**` renders in WhatsApp as a bold word wearing two stray
        # asterisks. The model writes Markdown whatever the guideline says.
        assert render_whatsapp("**bold** and __also__") == "*bold* and _also_"

    def test_nul_and_lone_surrogates_are_replaced(self):
        rendered = render_whatsapp("a\x00b\ud800c")

        assert rendered == "a�b�c"

    def test_more_than_two_blank_lines_collapse(self):
        assert render_whatsapp("a\n\n\n\n\nb") == "a\n\nb"

    def test_exactly_the_limit_is_not_truncated(self):
        text = "a" * WHATSAPP_TEXT_LIMIT

        rendered = render_whatsapp(text)

        assert rendered == text
        assert len(rendered) == 4096

    def test_one_character_over_the_limit_truncates_within_it(self):
        rendered = render_whatsapp("a" * (WHATSAPP_TEXT_LIMIT + 1))

        assert rendered.endswith(TRUNCATION_SUFFIX)
        assert len(rendered) <= WHATSAPP_TEXT_LIMIT

    def test_the_suffix_is_accounted_for_inside_the_limit(self):
        # The failure this catches is a truncation that cuts to the limit and
        # then appends, producing a message Meta refuses.
        rendered = render_whatsapp("b" * 10_000)

        assert len(rendered) <= WHATSAPP_TEXT_LIMIT
        assert len(rendered) > WHATSAPP_TEXT_LIMIT - len(TRUNCATION_SUFFIX) - 8

    def test_truncation_does_not_split_a_combining_sequence(self):
        # A base character and its combining marks are one grapheme; cutting
        # between them leaves a mark attached to whatever precedes it.
        text = "é" * 4000
        rendered = render_whatsapp(text)

        body = rendered[: -len(TRUNCATION_SUFFIX)]
        assert body and len(rendered) <= WHATSAPP_TEXT_LIMIT
        # The discriminating property is where the cut fell, not what the body
        # ends with: a cluster kept whole still ends in a combining mark. A
        # naive cut at the character limit lands between the base and its mark,
        # which is what this catches.
        tail = text[len(body):]
        assert tail and unicodedata.combining(tail[0]) == 0

    def test_a_limit_below_the_suffix_still_holds(self):
        # Both entry points expose `limit`, and the naive arithmetic
        # (`limit - len(suffix)`, floored at zero) returns the whole suffix —
        # a string *longer* than the limit, from a function whose contract is
        # that it is not.
        for limit in (0, 1, 10, len(TRUNCATION_SUFFIX) - 1):
            assert len(render_whatsapp("z" * 200, limit=limit)) <= limit

    def test_an_emoji_sequence_is_the_stated_limitation_not_a_claim(self):
        # `"🙂" * 5000` asserts nothing about the code: an astral character is
        # one code point, so no `str` slice can halve it and `"�" not in
        # rendered` is true of `text[:limit]` too. What `_truncate` actually
        # guards is `unicodedata.combining`, which is zero for a zero-width
        # joiner — so a ZWJ sequence *is* cut, and the docstring says so. This
        # states the real behaviour rather than dressing a tautology up as a
        # guarantee.
        family = "\U0001f468‍\U0001f469‍\U0001f467"
        rendered = render_whatsapp(family * 2000)

        assert len(rendered) <= WHATSAPP_TEXT_LIMIT
        body = rendered[: -len(TRUNCATION_SUFFIX)]
        assert (family * 2000).startswith(body)

    def test_the_template_parameter_is_capped_at_nine_hundred(self):
        rendered = render_template_parameter("c" * 5000)

        assert len(rendered) <= TEMPLATE_PARAMETER_LIMIT == 900
        assert rendered.endswith("]")

    def test_the_template_parameter_carries_no_newline_tab_or_run_of_spaces(self):
        rendered = render_template_parameter("one\ntwo\tthree     four\r\nfive")

        assert "\n" not in rendered and "\t" not in rendered and "\r" not in rendered
        assert "    " not in rendered
        assert "one two three four five" in rendered

    def test_the_template_parameter_drops_control_characters(self):
        rendered = render_template_parameter("a\x07b\x00c")

        assert "\x07" not in rendered and "\x00" not in rendered


# ---------------------------------------------------------------------------
# The customer service window
# ---------------------------------------------------------------------------


class TestTheServiceWindow:
    def test_the_local_window_is_five_minutes_short_of_metas(self):
        assert SERVICE_WINDOW == timedelta(hours=23, minutes=55)

    @pytest.mark.parametrize(
        "age, expected",
        [
            (timedelta(0), True),
            (timedelta(hours=23, minutes=54), True),
            (timedelta(hours=23, minutes=56), False),
            (timedelta(hours=48), False),
        ],
    )
    def test_the_window_closes_at_the_local_margin(self, tmp_path, age, expected):
        config = _config(tmp_path)
        _bind(config, window=age)
        with db.get_db(config.db_path) as conn:
            binding = db.get_whatsapp_binding(conn, "alice")

        assert service_window_open(binding) is expected

    def test_a_binding_that_never_wrote_in_has_no_window(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, window=None)
        with db.get_db(config.db_path) as conn:
            binding = db.get_whatsapp_binding(conn, "alice")

        assert service_window_open(binding) is False

    def test_no_binding_has_no_window(self):
        assert service_window_open(None) is False


# ---------------------------------------------------------------------------
# The outbound ledger
# ---------------------------------------------------------------------------


class TestTheLedgerClaim:
    async def test_one_logical_output_is_claimed_once_under_concurrency(
        self, tmp_path,
    ):
        started = threading.Event()
        release = threading.Event()

        async def blocking(_request):
            started.set()
            await asyncio.to_thread(release.wait, 2)
            return WhatsAppSendResult("wamid.only")

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient(on_send=blocking)

        first = asyncio.create_task(deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice",
            text="done", client=client,
        ))
        assert await asyncio.to_thread(started.wait, 2)
        second = await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice",
            text="done", client=client,
        )
        release.set()
        first_record = await first

        assert first_record.status == "accepted"
        assert second.status == "pending"
        assert len(client.requests) == 1
        assert len(_rows(config)) == 1

    @pytest.mark.parametrize(
        "status, claimed",
        [pytest.param("accepted", True, id="accepted-claimed")] + [
            pytest.param(status, False, id=f"{status}-unclaimed") for status in
            ["accepted", "sent", "delivered", "read", "failed", *sorted(LOCAL_TERMINAL_STATES)]
        ],
    )
    async def test_no_state_but_an_unclaimed_pending_is_ever_resent(
        self, tmp_path, status, claimed,
    ):
        """Both halves of the settled test, because they cover different rows.

        With `claimed_at` set, `row["claimed_at"] is not None` alone answers,
        so the `_NO_RESEND` half of the condition is never reached — delete it
        and every case here stays green. That matters because `_claim` writes
        `claimed_at = None` for every *blocked* outcome, so a `window_closed`,
        `opted_out`, `billing_blocked`, `budget_exhausted` or `unconfigured`
        row exists with a NULL claim and is protected by `_NO_RESEND` and
        nothing else. The unclaimed half is the one that exercises it.
        """
        config = _config(tmp_path)
        _bind(config)
        stamp = "datetime('now')" if claimed else "NULL"
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO sent_whatsapp (logical_key, user_id, send_kind, status, "
                f"body_chars, body_sha256, claimed_at, attempted_at, created_at, "
                f"updated_at) VALUES (?, 'alice', 'service', ?, 4, 'x', "
                f"{stamp}, {stamp}, datetime('now'), datetime('now'))",
                ("task-result:9", status),
            )
        client = _FakeClient()

        record = await deliver_whatsapp(
            config, logical_key="task-result:9", user_id="alice",
            text="done", client=client,
        )

        assert record.status == status
        assert client.requests == []
        assert len(_rows(config)) == 1

    async def test_an_unclaimed_pending_row_is_claimable(self, tmp_path):
        config = _config(tmp_path)
        _bind(config)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO sent_whatsapp (logical_key, user_id, send_kind, status, "
                "body_chars, body_sha256, created_at, updated_at) "
                "VALUES ('task-result:4', 'alice', 'service', 'pending', 0, '', "
                "datetime('now'), datetime('now'))"
            )
        client = _FakeClient()

        record = await deliver_whatsapp(
            config, logical_key="task-result:4", user_id="alice",
            text="done", client=client,
        )

        assert record.status == "accepted"
        assert len(client.requests) == 1

    async def test_the_row_is_committed_before_the_first_api_call(self, tmp_path):
        config = _config(tmp_path)
        _bind(config)
        seen: list[str] = []

        async def observe(_request):
            seen.extend(row["status"] for row in _rows(config, "task-result:2"))
            return WhatsAppSendResult("wamid.x")

        await deliver_whatsapp(
            config, logical_key="task-result:2", user_id="alice",
            text="done", client=_FakeClient(on_send=observe),
        )

        assert seen == ["pending"]
        row = _rows(config, "task-result:2")[0]
        assert row["claimed_at"] and row["attempted_at"]

    async def test_a_raise_between_the_claim_and_the_send_settles_the_row(
        self, tmp_path, monkeypatch,
    ):
        """The stuck-row failure the claim makes possible.

        `claimed_at` is committed before anything reaches the network, so from
        that instant every later call reads the row as settled and returns
        without sending. A raise in between would leave the answer lost with
        no row saying so and no alert — worse than any state the ledger can
        record, because nothing anywhere knows it happened.
        """
        config = _config(tmp_path)
        _bind(config)

        def explode(*_args, **_kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(
            "istota.transport.whatsapp.outbound.current_destination", explode,
        )
        client = _FakeClient()

        record = await deliver_whatsapp(
            config, logical_key="task-result:20", user_id="alice",
            text="done", client=client,
        )

        # `failed`, not `unknown`: the binding read runs before the first byte,
        # so this is provably a message that never left — and `unknown` is the
        # one state that says it may have and that nobody can resolve.
        assert record.status == "failed"
        assert client.requests == []
        assert _alerts(config)

    async def test_a_cancellation_mid_send_still_settles_the_row(
        self, tmp_path,
    ):
        # `deliver_event_responses` runs as a FastAPI background task and
        # `send_record` runs inside `run_coro`, so a shutdown delivers
        # `CancelledError` — which is not an `Exception` and would otherwise
        # leave the claimed row stuck on the one path where the send may
        # already be on the wire.
        config = _config(tmp_path)
        _bind(config)

        async def cancelled(_request):
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await deliver_whatsapp(
                config, logical_key="task-result:21", user_id="alice",
                text="done", client=_FakeClient(on_send=cancelled),
            )

        assert [row["status"] for row in _rows(config)] == ["unknown"]

    async def test_a_duplicate_meta_message_id_settles_unknown(self, tmp_path):
        # `sent_whatsapp` has UNIQUE(meta_message_id). Nothing here resends, so
        # a collision is a Meta or a clock anomaly rather than our doing, and
        # the honest record is that we do not know what became of this one.
        config = _config(tmp_path)
        _bind(config)
        await deliver_whatsapp(
            config, logical_key="task-result:22", user_id="alice", text="a",
            client=_FakeClient(WhatsAppSendResult("wamid.same")),
        )

        record = await deliver_whatsapp(
            config, logical_key="task-result:23", user_id="alice", text="b",
            client=_FakeClient(WhatsAppSendResult("wamid.same")),
        )

        assert record.status == "unknown"
        assert record.meta_message_id is None
        assert _rows(config, "task-result:22")[0]["status"] == "accepted"

    async def test_the_ledger_stores_no_body_and_no_destination(self, tmp_path):
        config = _config(tmp_path)
        _bind(config)

        await deliver_whatsapp(
            config, logical_key="task-result:3", user_id="alice",
            text="the private answer", client=_FakeClient(),
        )

        row = _rows(config, "task-result:3")[0]
        stored = " ".join(str(value) for value in tuple(row))
        assert "the private answer" not in stored
        assert USER_BSUID not in stored and USER_NUMBER not in stored
        assert row["body_chars"] == len("the private answer")
        assert len(row["body_sha256"]) == 64


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


class TestTheSend:
    async def test_an_accepted_send_records_metas_message_id(self, tmp_path):
        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient(WhatsAppSendResult("wamid.abc"))

        record = await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice",
            text="done", task_id=None, client=client,
        )

        assert record.status == "accepted"
        assert record.meta_message_id == "wamid.abc"
        assert _rows(config, "task-result:1")[0]["meta_message_id"] == "wamid.abc"

    async def test_the_destination_is_the_binding_read_immediately_before_the_call(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "UPDATE whatsapp_user_bindings SET send_id = 'US.newdestination' "
                "WHERE user_id = 'alice'"
            )
        client = _FakeClient()

        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice",
            text="done", client=client,
        )

        assert client.requests[0].to == "US.newdestination"
        assert client.requests[0].kind == "service"

    async def test_a_binding_with_no_send_id_falls_back_to_the_bootstrap_number(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config, bsuid="", send_id="")
        client = _FakeClient()

        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice",
            text="done", client=client,
        )

        assert client.requests[0].to == USER_NUMBER

    async def test_a_definite_rejection_fails_the_row_and_alerts_off_whatsapp(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient(WhatsAppSendFailure(True, "131047", "meta rejected"))

        record = await deliver_whatsapp(
            config, logical_key="task-result:5", user_id="alice",
            text="done", task_id=None, client=client,
        )

        assert record.status == "failed"
        assert record.error_code == "131047"
        assert [row["title"] for row in _alerts(config)] == [
            "WhatsApp delivery failed — a notification"
        ]

    async def test_an_ambiguous_outcome_is_unknown_and_is_never_resent(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient(WhatsAppSendFailure(False, None, "delivery outcome unknown"))

        record = await deliver_whatsapp(
            config, logical_key="task-result:6", user_id="alice",
            text="done", client=client,
        )
        again = await deliver_whatsapp(
            config, logical_key="task-result:6", user_id="alice",
            text="done", client=client,
        )

        assert record.status == "unknown"
        assert again.status == "unknown"
        assert len(client.requests) == 1

    async def test_a_send_that_raises_is_ambiguous_rather_than_failed(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config)

        async def explode(_request):
            raise RuntimeError("boom")

        record = await deliver_whatsapp(
            config, logical_key="task-result:7", user_id="alice",
            text="done", client=_FakeClient(on_send=explode),
        )

        assert record.status == "unknown"

    async def test_an_opted_out_binding_blocks_the_send(self, tmp_path):
        config = _config(tmp_path)
        _bind(config)
        with db.get_db(config.db_path) as conn:
            db.set_whatsapp_opt_out(conn, "alice", True)
        client = _FakeClient()

        record = await deliver_whatsapp(
            config, logical_key="task-result:8", user_id="alice",
            text="done", client=client,
        )

        assert record.status == "opted_out"
        assert client.requests == []
        # Alerted, and off WhatsApp. A confirmation prompt blocked here has to
        # reach the user somewhere, or the task parks until it expires.
        assert [row["title"] for row in _alerts(config)] == [
            "WhatsApp delivery blocked by an opt-out — a notification"
        ]

    async def test_the_stop_acknowledgement_is_the_one_send_an_opt_out_allows(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config)
        with db.get_db(config.db_path) as conn:
            db.set_whatsapp_opt_out(conn, "alice", True)
        client = _FakeClient()

        record = await deliver_whatsapp(
            config, logical_key="opt-out:wamid.1", user_id="alice",
            text="You will get no further WhatsApp messages.",
            client=client, ignore_opt_out=True,
        )

        assert record.status == "accepted"
        assert len(client.requests) == 1

    async def test_a_user_with_no_binding_is_unconfigured(self, tmp_path):
        config = _config(tmp_path)
        client = _FakeClient()

        record = await deliver_whatsapp(
            config, logical_key="task-result:10", user_id="alice",
            text="done", client=client,
        )

        assert record.status == "unconfigured"
        assert client.requests == []
        assert _alerts(config)

    async def test_a_closed_window_blocks_the_send_and_alerts_off_whatsapp(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config, window=timedelta(hours=30))
        client = _FakeClient()

        record = await deliver_whatsapp(
            config, logical_key="task-result:11", user_id="alice",
            text="done", task_id=None, client=client,
        )

        assert record.status == "window_closed"
        assert client.requests == []
        titles = [row["title"] for row in _alerts(config)]
        assert titles == ["WhatsApp delivery blocked by a closed service window "
                          "— a notification"]

    async def test_a_half_configured_template_never_becomes_a_free_form_send(
        self, tmp_path,
    ):
        """An unusable template is refused, never quietly downgraded.

        A closed window has exactly two answers: the configured template, or a
        recorded refusal. What it must never do is fall through to a free-form
        service message, which Meta would either reject or price as a template
        on a deployment that asked for neither. Here the template is enabled
        with no language, so it is refused at the config rung as
        `unconfigured` — a state an operator can act on, and no send.
        """
        config = _config(tmp_path, billing_policy="allow_paid")
        config.whatsapp.cloud.proactive_template.enabled = True
        config.whatsapp.cloud.proactive_template.name = "istota_result"
        config.whatsapp.cloud.proactive_template.language = ""
        _bind(config, window=timedelta(hours=30))
        client = _FakeClient()

        assert template_available(config) is False
        record = await deliver_whatsapp(
            config, logical_key="task-result:12", user_id="alice",
            text="done", client=client,
        )

        assert record.status == "unconfigured"
        assert client.requests == []

    async def test_an_open_billing_circuit_blocks_every_send(self, tmp_path):
        config = _config(tmp_path)
        _bind(config)
        with db.get_db(config.db_path) as conn:
            db.block_whatsapp_billing(conn, "wamid.billable")
        client = _FakeClient()

        record = await deliver_whatsapp(
            config, logical_key="task-result:13", user_id="alice",
            text="done", client=client,
        )

        assert record.status == "billing_blocked"
        assert client.requests == []

    async def test_a_disabled_transport_records_unconfigured_without_calling(
        self, tmp_path,
    ):
        config = _config(tmp_path, enabled=False)
        _bind(config)
        client = _FakeClient()

        record = await deliver_whatsapp(
            config, logical_key="task-result:14", user_id="alice",
            text="done", client=client,
        )

        assert record.status == "unconfigured"
        assert client.requests == []

    async def test_the_body_reaching_meta_is_the_rendered_one(self, tmp_path):
        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()

        await deliver_whatsapp(
            config, logical_key="task-result:15", user_id="alice",
            text="```\nplain\n```", client=client,
        )

        assert client.requests[0].text == "plain"

    async def test_confirmation_buttons_reach_the_adapter_as_plain_data(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()

        await deliver_whatsapp(
            config, logical_key="confirmation:1", user_id="alice",
            text="Proceed?", client=client,
            buttons=(("confirm:7:yes", "Yes"), ("confirm:7:no", "No")),
        )

        assert client.requests[0].buttons == (
            ("confirm:7:yes", "Yes"), ("confirm:7:no", "No"),
        )

    async def test_a_message_with_buttons_is_capped_at_the_interactive_limit(
        self, tmp_path,
    ):
        """The limit that is not 4,096.

        A message carrying quick-reply buttons is an `interactive` Cloud API
        object, whose body caps at 1,024 characters. Rendering a confirmation
        prompt at the plain-text limit means Meta refuses every question longer
        than that with a 4xx — which `_classify` reads as definite, so the row
        goes `failed`, the question is asked nowhere, and the task parks until
        it expires. The model's answer is unbounded, so it is the ordinary case.
        """
        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()

        await deliver_whatsapp(
            config, logical_key="confirmation:2", user_id="alice",
            text="q" * 5000, client=client,
            buttons=(("confirm:7:yes", "Yes"),),
        )
        await deliver_whatsapp(
            config, logical_key="task-result:2", user_id="alice",
            text="q" * 5000, client=client,
        )

        with_buttons, without = client.requests
        assert len(with_buttons.text) <= 1024
        assert 1024 < len(without.text) <= WHATSAPP_TEXT_LIMIT


# ---------------------------------------------------------------------------
# Delivery and status callbacks
# ---------------------------------------------------------------------------


def _delivery(message_id="wamid.abc", status="sent", **overrides):
    fields = dict(
        message_id=message_id,
        waba_id=WABA_ID,
        phone_number_id=PHONE_NUMBER_ID,
        recipient_id="15551234567",
        status=status,
        occurred_at=datetime.now(timezone.utc),
        error_code=None,
        billable=None,
        pricing_model=None,
        pricing_category=None,
        pricing_type=None,
    )
    fields.update(overrides)
    return WhatsAppDeliveryEvent(**fields)


async def _accepted_row(config, logical_key="task-result:1", meta_id="wamid.abc"):
    _bind(config)
    await deliver_whatsapp(
        config, logical_key=logical_key, user_id="alice", text="done",
        client=_FakeClient(WhatsAppSendResult(meta_id)),
    )


class TestDeliveryStates:
    async def test_the_ladder_advances_and_never_regresses(self, tmp_path):
        config = _config(tmp_path)
        await _accepted_row(config)

        seen = []
        with db.get_db(config.db_path) as conn:
            for status in ("sent", "delivered", "read", "delivered", "sent"):
                disposition, record, _raised = apply_delivery_event(
                    conn, config, _delivery(status=status),
                )
                seen.append((disposition, record.status))

        assert seen == [
            ("delivery_updated", "sent"),
            ("delivery_updated", "delivered"),
            ("delivery_updated", "read"),
            ("delivery_stale", "read"),
            ("delivery_stale", "read"),
        ]

    async def test_read_before_delivered_wins(self, tmp_path):
        config = _config(tmp_path)
        await _accepted_row(config)

        with db.get_db(config.db_path) as conn:
            apply_delivery_event(conn, config, _delivery(status="read"))
            disposition, record, _raised = apply_delivery_event(
                conn, config, _delivery(status="delivered"),
            )

        assert disposition == "delivery_stale"
        assert record.status == "read"

    async def test_failed_is_terminal_and_raises_one_alert(self, tmp_path):
        config = _config(tmp_path)
        await _accepted_row(config)

        with db.get_db(config.db_path) as conn:
            apply_delivery_event(conn, config, _delivery(status="sent"))
            failed, record, alerts = apply_delivery_event(
                conn, config, _delivery(status="failed", error_code="131026"),
            )
            after, later, second_alerts = apply_delivery_event(
                conn, config, _delivery(status="delivered"),
            )

        assert failed == "delivery_updated"
        assert record.status == "failed" and record.error_code == "131026"
        assert len(alerts) == 1
        assert after == "delivery_duplicate" and later.status == "failed"
        assert second_alerts == ()

    async def test_an_unknown_message_id_is_acknowledged(self, tmp_path, caplog):
        config = _config(tmp_path)
        _bind(config)

        with caplog.at_level("WARNING"), db.get_db(config.db_path) as conn:
            disposition, record, alerts = apply_delivery_event(
                conn, config, _delivery(message_id="wamid.nothing"),
            )

        assert (disposition, record, alerts) == ("delivery_unknown", None, ())
        assert "wamid.nothing" not in caplog.text

    async def test_a_status_never_reaches_a_local_terminal_row(self, tmp_path):
        config = _config(tmp_path)
        _bind(config, window=timedelta(hours=30))
        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="done",
            client=_FakeClient(),
        )
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "UPDATE sent_whatsapp SET meta_message_id = 'wamid.abc' "
                "WHERE logical_key = 'task-result:1'"
            )
            disposition, record, _raised = apply_delivery_event(
                conn, config, _delivery(status="delivered"),
            )

        assert disposition == "delivery_duplicate"
        assert record.status == "window_closed"

    async def test_the_webhook_batch_applies_a_status(self, tmp_path):
        from istota.transport.whatsapp.webhook import handle_whatsapp_batch

        config = _config(tmp_path)
        await _accepted_row(config)

        with db.get_db(config.db_path) as conn:
            results = handle_whatsapp_batch(conn, config, [_delivery(status="sent")])

        assert [r.disposition for r in results] == ["delivery_updated"]
        assert _rows(config, "task-result:1")[0]["status"] == "sent"

    async def test_a_status_carrying_no_pricing_leaves_the_columns_null(
        self, tmp_path,
    ):
        # "Pricing data is absent: retain NULL; do not infer free or paid."
        # Meta puts pricing on some statuses and not others, and a default of
        # either value would be istota inventing an observation.
        config = _config(tmp_path)
        await _accepted_row(config)

        with db.get_db(config.db_path) as conn:
            apply_delivery_event(conn, config, _delivery(status="sent"))

        row = _rows(config, "task-result:1")[0]
        assert row["billable"] is None
        assert row["pricing_model"] is None
        assert row["pricing_category"] is None
        assert row["pricing_type"] is None


# ---------------------------------------------------------------------------
# The status callback that overtakes our own id write (ISSUE-490)
# ---------------------------------------------------------------------------


def _parked(config):
    with db.get_db(config.db_path) as conn:
        return conn.execute(
            "SELECT message_fingerprint, status, error_code, billable, parked_at "
            "FROM whatsapp_parked_status ORDER BY id"
        ).fetchall()


def _status_during_send(config, *events):
    """A client that fires status callbacks before it answers the send.

    This is the race the issue reports, made deterministic: at the moment
    `client.send` is running, the ledger row is claimed `pending` and Meta's
    id has not been written, because Meta mints it in the reply this call has
    not yet returned. A status arriving here matches no row.
    """
    dispositions: list[str] = []

    async def on_send(request):
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for event in events:
                dispositions.append(apply_delivery_event(conn, config, event)[0])
        return WhatsAppSendResult("wamid.race")

    return _FakeClient(on_send=on_send), dispositions


class TestAStatusThatOvertakesTheIdWrite:
    async def test_a_failed_status_still_fails_the_row_and_alerts(self, tmp_path):
        config = _config(tmp_path)
        _bind(config)
        client, dispositions = _status_during_send(
            config,
            _delivery(message_id="wamid.race", status="failed", error_code="131026"),
        )

        record = await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="done",
            client=client,
        )

        assert dispositions == ["delivery_parked"]
        row = _rows(config, "task-result:1")[0]
        assert row["status"] == "failed"
        assert row["error_code"] == "131026"
        # The caller is told the send failed, not that Meta accepted it.
        assert record.status == "failed"
        assert [alert["source"] for alert in _alerts(config)] == ["task_alert"]
        assert _parked(config) == []

    async def test_parked_statuses_apply_in_arrival_order_and_stop_at_failed(
        self, tmp_path,
    ):
        # Three statuses overtake the id write. They must be replayed in the
        # order Meta sent them and through the same monotonic ladder a status
        # arriving normally takes, which is what stops the trailing `delivered`
        # reopening a row the `failed` closed.
        config = _config(tmp_path)
        _bind(config)
        client, dispositions = _status_during_send(
            config,
            _delivery(message_id="wamid.race", status="sent"),
            _delivery(message_id="wamid.race", status="failed", error_code="131026"),
            _delivery(message_id="wamid.race", status="delivered"),
        )

        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="done",
            client=client,
        )

        assert dispositions == ["delivery_parked"] * 3
        row = _rows(config, "task-result:1")[0]
        assert row["status"] == "failed" and row["error_code"] == "131026"
        assert len(_alerts(config)) == 1

    async def test_a_billable_status_trips_the_circuit_through_the_park(
        self, tmp_path,
    ):
        # Money: the circuit is what stops the *next* send being charged, so a
        # billable status must not be lost to the race either.
        config = _config(tmp_path)
        _bind(config)
        client, _dispositions = _status_during_send(
            config,
            _delivery(
                message_id="wamid.race", status="sent", billable=True,
                pricing_model="PMP", pricing_category="utility",
            ),
        )

        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="done",
            client=client,
        )

        row = _rows(config, "task-result:1")[0]
        assert row["status"] == "sent" and row["billable"] == 1
        assert row["pricing_category"] == "utility"
        with db.get_db(config.db_path) as conn:
            assert db.whatsapp_billing_block(conn) is not None
        assert [alert["dedup_key"] for alert in _alerts(config)] == [
            "whatsapp:billing-blocked",
        ]

    async def test_a_status_with_no_send_in_flight_is_discarded_as_before(
        self, tmp_path, caplog,
    ):
        # The bound. Parking every unmatched id would hand a number previously
        # used by another application an unbounded write; a status can only
        # belong to us while one of our own sends sits between its claim and
        # its settle.
        config = _config(tmp_path)
        await _accepted_row(config)

        with caplog.at_level("WARNING"), db.get_db(config.db_path) as conn:
            disposition, record, alerts = apply_delivery_event(
                conn, config, _delivery(message_id="wamid.nothing", status="failed"),
            )

        assert (disposition, record, alerts) == ("delivery_unknown", None, ())
        assert _parked(config) == []
        assert "wamid.nothing" not in caplog.text

    async def test_a_parked_status_is_pruned_once_the_window_has_passed(
        self, tmp_path,
    ):
        # A send killed between its claim and its settle leaves an in-flight
        # row for ever, so the in-flight gate alone does not bound the table.
        config = _config(tmp_path)
        _bind(config)
        stranded = message_fingerprint("wamid.stranded")
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO whatsapp_parked_status "
                "(message_fingerprint, status, parked_at) VALUES (?, ?, ?)",
                (stranded, "failed", _sql_now(-timedelta(days=1))),
            )
        assert [row["message_fingerprint"] for row in _parked(config)] == [stranded]
        client, _dispositions = _status_during_send(
            config, _delivery(message_id="wamid.race", status="sent"),
        )

        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="done",
            client=client,
        )

        # `wamid.race` left on the drain; `wamid.stranded` names no send this
        # deployment ever made and only the window can clear it.
        assert _parked(config) == []
        assert _rows(config, "task-result:1")[0]["status"] == "sent"

    async def test_a_redelivered_status_parks_once(self, tmp_path):
        # Meta retries a whole batch on any non-2xx, so the same status can be
        # parked twice. The ladder makes the replay harmless either way; the
        # unique key is what keeps a retry storm from filling the table. The
        # row count has to be read *inside* the send, because the drain empties
        # the table before the caller gets a chance to look.
        config = _config(tmp_path)
        _bind(config)
        event = _delivery(message_id="wamid.race", status="sent")
        held: list[int] = []

        async def on_send(request):
            with db.get_db(config.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                apply_delivery_event(conn, config, event)
                apply_delivery_event(conn, config, event)
                held.append(
                    conn.execute(
                        "SELECT count(*) FROM whatsapp_parked_status"
                    ).fetchone()[0]
                )
            return WhatsAppSendResult("wamid.race")

        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="done",
            client=_FakeClient(on_send=on_send),
        )

        assert held == [1]
        assert _rows(config, "task-result:1")[0]["status"] == "sent"

    async def test_a_second_callback_for_one_status_merges_rather_than_drops(
        self, tmp_path,
    ):
        # Not a redelivery: the same status seen twice with the error code only
        # on the second. `_observe_pricing`'s rule is latest-non-NULL-wins, and
        # the park must not invert it for the length of the window.
        config = _config(tmp_path)
        _bind(config)
        client, _dispositions = _status_during_send(
            config,
            _delivery(message_id="wamid.race", status="failed"),
            _delivery(message_id="wamid.race", status="failed",
                      error_code="131026", billable=True),
        )

        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="done",
            client=client,
        )

        row = _rows(config, "task-result:1")[0]
        assert row["status"] == "failed"
        assert row["error_code"] == "131026"
        assert row["billable"] == 1

    async def test_no_raw_meta_message_id_is_written_to_the_parking_table(
        self, tmp_path,
    ):
        # A parked status may well be about a message istota never sent — the
        # in-flight gate is deployment-wide — so the key is the fingerprint
        # every log line in the transport already uses.
        config = _config(tmp_path)
        _bind(config)
        seen: list[str] = []

        async def on_send(request):
            with db.get_db(config.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                apply_delivery_event(
                    conn, config,
                    _delivery(message_id="wamid.foreign", status="failed"),
                )
                seen.extend(
                    " ".join(str(value) for value in tuple(row))
                    for row in conn.execute("SELECT * FROM whatsapp_parked_status")
                )
            return WhatsAppSendResult("wamid.race")

        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="done",
            client=_FakeClient(on_send=on_send),
        )

        assert seen and all("wamid.foreign" not in row for row in seen)
        assert any(message_fingerprint("wamid.foreign") in row for row in seen)

    async def test_a_failing_replay_never_costs_the_accepted_id(
        self, tmp_path, monkeypatch,
    ):
        # The replay runs in its own transaction, after the settle has
        # committed. Sharing one transaction reads better and is wrong: a raise
        # out of any replay — a notification write, the admin file the billing
        # alert reads — would unwind the `meta_message_id` write with it, and a
        # message Meta accepted whose id was never recorded can never be
        # matched by a later status. That is worse than the bug being fixed.
        from istota.transport.whatsapp import outbound as outbound_module

        config = _config(tmp_path)
        _bind(config)
        client, _dispositions = _status_during_send(
            config, _delivery(message_id="wamid.race", status="failed"),
        )

        def boom(*args, **kwargs):
            raise RuntimeError("replay exploded")

        monkeypatch.setattr(outbound_module, "_drain_parked_statuses", boom)
        record = await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="done",
            client=client,
        )

        row = _rows(config, "task-result:1")[0]
        assert row["status"] == "accepted"
        assert row["meta_message_id"] == "wamid.race"
        assert record.status == "accepted"

    async def test_a_settled_row_is_never_reopened_by_a_second_settle(
        self, tmp_path,
    ):
        # `deliver_whatsapp`'s escape wrapper settles `unknown` on any escape,
        # and a cancellation can arrive after the first settle has already
        # committed — now with a `failed` a replayed status put there. `unknown`
        # is the one state an operator can never resolve, so the write refuses a
        # row that is already terminal rather than trusting its callers.
        from istota.transport.whatsapp.outbound import _settle

        config = _config(tmp_path)
        await _accepted_row(config)
        with db.get_db(config.db_path) as conn:
            apply_delivery_event(
                conn, config, _delivery(status="failed", error_code="131026"),
            )

        record = await asyncio.to_thread(
            _settle, config, "task-result:1", "unknown",
        )

        assert record.status == "failed" and record.error_code == "131026"
        assert _rows(config, "task-result:1")[0]["status"] == "failed"

    async def test_the_window_is_pruned_even_when_nothing_is_in_flight(
        self, tmp_path,
    ):
        # The prune runs before the in-flight gate, not after it. Behind the
        # gate, the only thing that clears the table is a *successful* park —
        # so a deployment that went quiet, which is exactly where a stranded
        # row is most likely, would keep its rows for good.
        config = _config(tmp_path)
        _bind(config)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO whatsapp_parked_status "
                "(message_fingerprint, status, parked_at) VALUES (?, ?, ?)",
                (message_fingerprint("wamid.stranded"), "failed",
                 _sql_now(-timedelta(days=1))),
            )

        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            disposition, _record, _alerts = apply_delivery_event(
                conn, config, _delivery(message_id="wamid.nothing"),
            )

        assert disposition == "delivery_unknown"
        assert _parked(config) == []

    def test_a_status_racing_the_id_write_is_never_lost(self, tmp_path):
        """Two real threads at the window, rather than an argument about locks.

        The batch takes `BEGIN IMMEDIATE` before its row lookup and holds it
        through the park; the settle's own write needs that same lock. So the
        two orders are the only two there are — the batch commits its park
        first and the settle drains it, or the batch looks up after the settle
        committed and finds the row. Either way the `failed` lands.
        """
        from istota.transport.whatsapp.webhook import handle_whatsapp_batch

        for attempt in range(12):
            config = _config(tmp_path / f"race{attempt}")
            _bind(config)
            barrier = threading.Barrier(2)
            event = _delivery(message_id="wamid.race", status="failed",
                              error_code="131026")

            async def on_send(request):
                barrier.wait(5)
                return WhatsAppSendResult("wamid.race")

            def send():
                return asyncio.run(deliver_whatsapp(
                    config, logical_key="task-result:1", user_id="alice",
                    text="done", client=_FakeClient(on_send=on_send),
                ))

            def callback():
                barrier.wait(5)
                with db.get_db(config.db_path) as conn:
                    #  takes the immediate transaction
                    # itself; that is the lock under test.
                    return handle_whatsapp_batch(conn, config, [event])

            with ThreadPoolExecutor(max_workers=2) as pool:
                sent = pool.submit(send)
                delivered = pool.submit(callback)
                sent.result(10)
                delivered.result(10)

            row = _rows(config, "task-result:1")[0]
            assert row["status"] == "failed", f"attempt {attempt}"
            assert row["error_code"] == "131026", f"attempt {attempt}"
            assert _parked(config) == [], f"attempt {attempt}"


# ---------------------------------------------------------------------------
# The monthly service-attempt reservation
# ---------------------------------------------------------------------------


def _claimed_rows(config, month, kind="service"):
    with db.get_db(config.db_path) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM sent_whatsapp WHERE send_kind = ? "
            "AND quota_month = ? AND claimed_at IS NOT NULL",
            (kind, month),
        ).fetchone()[0]


class TestTheQuotaMonth:
    def test_the_month_is_computed_in_the_waba_timezone(self, tmp_path):
        """The whole reason the timezone is configured rather than assumed.

        Meta's allowance is a calendar month on the business account, and a
        deployment whose WABA sits at UTC+14 rolls over fourteen hours before
        UTC does. Counting in the daemon's own zone would hand back a fresh
        allowance early — or, at UTC-11, keep spending last month's.
        """
        instant = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)

        assert quota_month(_config(tmp_path), now=instant) == "2026-09"
        ahead = _config(tmp_path / "a", business_timezone="Pacific/Kiritimati")
        assert quota_month(ahead, now=instant) == "2026-10"

    def test_a_zone_behind_utc_keeps_the_earlier_month(self, tmp_path):
        instant = datetime(2026, 10, 1, 4, 0, tzinfo=timezone.utc)
        behind = _config(tmp_path, business_timezone="Pacific/Midway")

        assert quota_month(behind, now=instant) == "2026-09"
        assert quota_month(_config(tmp_path / "b"), now=instant) == "2026-10"

    def test_an_unresolvable_zone_falls_back_to_utc_without_raising(self, tmp_path):
        # `load_config` refuses an invalid zone, so this is the shape where the
        # tzdata a running daemon can reach differs from the one that validated
        # the file. Raising here would escape the claim transaction.
        config = _config(tmp_path)
        config.whatsapp.cloud.business_timezone = "Nowhere/Atlantis"
        instant = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)

        assert quota_month(config, now=instant) == "2026-09"

    async def test_a_claim_stamps_the_month_on_the_row(self, tmp_path):
        config = _config(tmp_path)
        _bind(config)

        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="done",
            client=_FakeClient(),
        )

        assert _rows(config, "task-result:1")[0]["quota_month"] == quota_month(config)


class TestTheMonthlyAttemptCap:
    async def test_the_cap_blocks_the_next_claim_with_no_api_call(self, tmp_path):
        config = _config(tmp_path, monthly_service_attempt_limit=2)
        _bind(config)
        client = _FakeClient()

        for index in range(2):
            await deliver_whatsapp(
                config, logical_key=f"task-result:{index}", user_id="alice",
                text="done", client=client,
            )
        blocked = await deliver_whatsapp(
            config, logical_key="task-result:2", user_id="alice", text="done",
            client=client,
        )

        assert blocked.status == "budget_exhausted"
        assert len(client.requests) == 2
        row = _rows(config, "task-result:2")[0]
        # Blocked, so never claimed — and therefore never counted against the
        # month it was refused in.
        assert row["claimed_at"] is None
        assert _claimed_rows(config, quota_month(config)) == 2

    async def test_a_blocked_claim_alerts_off_whatsapp(self, tmp_path):
        config = _config(tmp_path, monthly_service_attempt_limit=1)
        _bind(config)
        client = _FakeClient()
        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="a",
            client=client,
        )

        await deliver_whatsapp(
            config, logical_key="task-result:2", user_id="alice", text="b",
            client=client,
        )

        titles = [row["title"] for row in _alerts(config)]
        assert any("monthly attempt cap" in title for title in titles)

    @pytest.mark.parametrize(
        "outcome, expected",
        [
            (WhatsAppSendFailure(True, "131047", "refused"), "failed"),
            (WhatsAppSendFailure(False, None, "unknown"), "unknown"),
        ],
        ids=["failed", "unknown"],
    )
    async def test_a_failed_or_unknown_attempt_still_consumes_the_cap(
        self, tmp_path, outcome, expected,
    ):
        """The bound is on *attempts*, and reclaiming one would weaken it.

        A failed send may still have been counted by Meta, and an ambiguous one
        may have been delivered — that is what `unknown` means. Handing either
        slot back turns a conservative cap into a cap that overshoots by the
        number of things that went wrong, which is exactly the population a
        deployment in trouble has most of.
        """
        config = _config(tmp_path, monthly_service_attempt_limit=1)
        _bind(config)

        first = await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="a",
            client=_FakeClient(outcome),
        )
        second = await deliver_whatsapp(
            config, logical_key="task-result:2", user_id="alice", text="b",
            client=_FakeClient(),
        )

        assert first.status == expected
        assert second.status == "budget_exhausted"

    async def test_a_locally_blocked_row_consumes_nothing(self, tmp_path):
        # A closed window, an opt-out or an open circuit never reached Meta and
        # never could have been billed, so they must not spend the allowance.
        config = _config(tmp_path, monthly_service_attempt_limit=1)
        _bind(config, window=timedelta(hours=30))
        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="a",
            client=_FakeClient(),
        )
        _bind(config, window=timedelta())

        record = await deliver_whatsapp(
            config, logical_key="task-result:2", user_id="alice", text="b",
            client=_FakeClient(),
        )

        assert record.status == "accepted"

    async def test_last_months_attempts_do_not_consume_this_month(self, tmp_path):
        config = _config(tmp_path, monthly_service_attempt_limit=1)
        _bind(config)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO sent_whatsapp (logical_key, user_id, send_kind, "
                "status, body_chars, body_sha256, quota_month, claimed_at, "
                "attempted_at, created_at, updated_at) VALUES "
                "('task-result:old', 'alice', 'service', 'delivered', 1, 'x', "
                "'1999-01', datetime('now'), datetime('now'), datetime('now'), "
                "datetime('now'))"
            )

        record = await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="a",
            client=_FakeClient(),
        )

        assert record.status == "accepted"

    def test_the_final_slot_goes_to_exactly_one_of_two_concurrent_claims(
        self, tmp_path,
    ):
        """The reservation is the claim, taken under one immediate transaction.

        Two workers reading the count and then writing their own row would both
        see the last free slot. `BEGIN IMMEDIATE` around the count and the
        insert together is what makes that impossible, and this drives two real
        threads at it rather than asserting the SQL looks right.
        """
        config = _config(tmp_path, monthly_service_attempt_limit=1)
        _bind(config)
        barrier = threading.Barrier(2)
        clients = [_FakeClient(), _FakeClient()]

        def attempt(index):
            barrier.wait(5)
            return asyncio.run(deliver_whatsapp(
                config, logical_key=f"task-result:{index}", user_id="alice",
                text="done", client=clients[index],
            ))

        with ThreadPoolExecutor(max_workers=2) as pool:
            records = list(pool.map(attempt, range(2)))

        assert sorted(r.status for r in records) == ["accepted", "budget_exhausted"]
        assert sum(len(c.requests) for c in clients) == 1
        assert _claimed_rows(config, quota_month(config)) == 1

    async def test_paid_mode_with_a_zero_limit_is_unlimited(self, tmp_path):
        config = _config(
            tmp_path, billing_policy="allow_paid", monthly_service_attempt_limit=0,
        )
        _bind(config)
        client = _FakeClient()

        records = [
            await deliver_whatsapp(
                config, logical_key=f"task-result:{index}", user_id="alice",
                text="done", client=client,
            )
            for index in range(4)
        ]

        assert {r.status for r in records} == {"accepted"}
        assert len(client.requests) == 4

    async def test_paid_mode_with_a_positive_budget_still_caps(self, tmp_path):
        config = _config(
            tmp_path, billing_policy="allow_paid", monthly_service_attempt_limit=1,
        )
        _bind(config)
        client = _FakeClient()
        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="a",
            client=client,
        )

        record = await deliver_whatsapp(
            config, logical_key="task-result:2", user_id="alice", text="b",
            client=client,
        )

        assert record.status == "budget_exhausted"

    async def test_a_zero_limit_under_free_guard_is_never_read_as_unlimited(
        self, tmp_path,
    ):
        """`0` means opposite things under the two policies.

        Driven at `attempt_limit` rather than end to end, because the whole
        send is refused a rung earlier: a non-positive limit under
        `free_guard` is a config error, so `_gate` answers `unconfigured` and
        nothing is sent at all. That is the safe direction and is asserted
        here too — but it also means the clamp below is only ever reached by a
        caller that skipped the config check, which is exactly the kind of
        change this states the rule against.
        """
        config = _config(tmp_path, monthly_service_attempt_limit=0)
        _bind(config)
        client = _FakeClient()

        assert attempt_limit(config) == 1  # the clamped floor, not unlimited
        paid = _config(
            tmp_path / "p", billing_policy="allow_paid",
            monthly_service_attempt_limit=0,
        )
        assert attempt_limit(paid) == 0  # unlimited, and only here

        record = await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="done",
            client=client,
        )
        assert record.status == "unconfigured"
        assert client.requests == []


# ---------------------------------------------------------------------------
# Pricing observation and the billable circuit
# ---------------------------------------------------------------------------


def _billable(config, message_id="wamid.abc", status="sent", **overrides):
    with db.get_db(config.db_path) as conn:
        return apply_delivery_event(
            conn, config,
            _delivery(message_id=message_id, status=status, billable=True, **overrides),
        )


class TestPricingObservation:
    async def test_every_pricing_field_is_stored_as_observed(self, tmp_path):
        config = _config(tmp_path, billing_policy="allow_paid")
        await _accepted_row(config)

        with db.get_db(config.db_path) as conn:
            apply_delivery_event(conn, config, _delivery(
                status="sent", billable=True, pricing_model="PMP",
                pricing_category="service", pricing_type="regular",
            ))

        row = _rows(config, "task-result:1")[0]
        assert row["billable"] == 1
        assert row["pricing_model"] == "PMP"
        assert row["pricing_category"] == "service"
        assert row["pricing_type"] == "regular"

    async def test_a_later_status_without_pricing_does_not_erase_it(self, tmp_path):
        config = _config(tmp_path, billing_policy="allow_paid")
        await _accepted_row(config)

        with db.get_db(config.db_path) as conn:
            apply_delivery_event(conn, config, _delivery(
                status="sent", billable=False, pricing_category="service",
            ))
            apply_delivery_event(conn, config, _delivery(status="delivered"))

        row = _rows(config, "task-result:1")[0]
        assert row["billable"] == 0
        assert row["pricing_category"] == "service"

    async def test_a_billable_observation_is_never_downgraded(self, tmp_path):
        # Two statuses disagreeing must not leave the row reading `free` while
        # the circuit the first one opened is still shut.
        config = _config(tmp_path)
        await _accepted_row(config)

        with db.get_db(config.db_path) as conn:
            apply_delivery_event(conn, config, _delivery(status="sent", billable=True))
            apply_delivery_event(
                conn, config, _delivery(status="delivered", billable=False),
            )

        assert _rows(config, "task-result:1")[0]["billable"] == 1


class TestTheBillableCircuit:
    async def test_the_first_billable_status_opens_the_circuit_and_alerts(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        await _accepted_row(config)

        disposition, _record, alerts = _billable(config)

        assert disposition == "delivery_updated"
        assert len(alerts) == 1
        with db.get_db(config.db_path) as conn:
            block = db.whatsapp_billing_block(conn)
        assert block is not None and block.billing_message_id == "wamid.abc"
        titles = [row["title"] for row in _alerts(config)]
        assert any("billable" in title.lower() for title in titles)

    async def test_the_alert_names_no_meta_message_id_in_full(self, tmp_path):
        config = _config(tmp_path)
        await _accepted_row(config)

        _billable(config)

        with db.get_db(config.db_path) as conn:
            rows = conn.execute(
                "SELECT title, body, dedup_key FROM notifications"
            ).fetchall()
        written = " ".join(str(value) for row in rows for value in tuple(row))
        assert "wamid.abc" not in written

    async def test_a_later_send_is_billing_blocked_and_calls_nobody(self, tmp_path):
        config = _config(tmp_path)
        await _accepted_row(config)
        _billable(config)
        client = _FakeClient()

        record = await deliver_whatsapp(
            config, logical_key="task-result:2", user_id="alice", text="next",
            client=client,
        )

        assert record.status == "billing_blocked"
        assert client.requests == []

    async def test_the_circuit_alerts_once(self, tmp_path):
        config = _config(tmp_path)
        await _accepted_row(config)

        first = _billable(config)
        second = _billable(config, status="delivered")

        assert len(first[2]) == 1
        assert second[2] == ()

    async def test_a_stale_status_still_carries_its_pricing_and_trips(
        self, tmp_path,
    ):
        """The observation is independent of the state machine, deliberately.

        Meta may put the pricing on a `delivered` that arrives after a `read`,
        which the ladder correctly refuses to apply. Reading the pricing only
        on an applied transition would throw away the evidence the circuit
        exists to act on, in exactly the out-of-order case the ladder is there
        for.
        """
        config = _config(tmp_path)
        await _accepted_row(config)
        with db.get_db(config.db_path) as conn:
            apply_delivery_event(conn, config, _delivery(status="read"))

        disposition, _record, alerts = _billable(config, status="delivered")

        assert disposition == "delivery_stale"
        assert len(alerts) == 1
        assert _rows(config, "task-result:1")[0]["billable"] == 1

    async def test_a_terminal_row_still_reports_a_billable_status(self, tmp_path):
        # A `failed` row Meta nonetheless priced is the loudest evidence there
        # is: money spent on a message nobody received.
        config = _config(tmp_path)
        await _accepted_row(config)
        with db.get_db(config.db_path) as conn:
            apply_delivery_event(conn, config, _delivery(status="failed"))

        disposition, _record, alerts = _billable(config, status="delivered")

        assert disposition == "delivery_duplicate"
        assert len(alerts) == 1
        with db.get_db(config.db_path) as conn:
            assert db.whatsapp_billing_block(conn) is not None

    async def test_billable_false_trips_nothing(self, tmp_path):
        config = _config(tmp_path)
        await _accepted_row(config)

        with db.get_db(config.db_path) as conn:
            _disposition, _record, alerts = apply_delivery_event(
                conn, config, _delivery(status="sent", billable=False),
            )
            assert db.whatsapp_billing_block(conn) is None
        assert alerts == ()

    async def test_paid_mode_records_the_pricing_and_opens_no_circuit(
        self, tmp_path,
    ):
        config = _config(tmp_path, billing_policy="allow_paid")
        await _accepted_row(config)

        _disposition, _record, alerts = _billable(config)

        assert alerts == ()
        with db.get_db(config.db_path) as conn:
            assert db.whatsapp_billing_block(conn) is None
        assert _rows(config, "task-result:1")[0]["billable"] == 1

    async def test_clearing_the_circuit_lets_a_send_through_again(self, tmp_path):
        config = _config(tmp_path)
        await _accepted_row(config)
        _billable(config)

        with db.get_db(config.db_path) as conn:
            assert db.clear_whatsapp_billing_block(conn) is True
        record = await deliver_whatsapp(
            config, logical_key="task-result:2", user_id="alice", text="next",
            client=_FakeClient(),
        )

        assert record.status == "accepted"

    async def test_the_alert_reaches_an_admin_and_not_only_the_recipient(
        self, tmp_path, monkeypatch,
    ):
        """The circuit is deployment-wide; the charged message is one user's.

        `sent_whatsapp.user_id` is whoever happened to receive the billable
        message, and on a multi-user deployment that is one non-admin's inbox
        — while the alert body asks for an operator action. The circuit trips
        exactly once, so nobody ever gets a second copy.
        """
        config = _config(tmp_path)
        config.users["carol"] = UserConfig()
        monkeypatch.setattr(
            "istota.config.load_admin_users", lambda *a, **k: {"carol"},
        )
        await _accepted_row(config)

        _disposition, _record, alerts = _billable(config)

        assert len(alerts) == 2
        with db.get_db(config.db_path) as conn:
            addressed = [
                row["user_id"] for row in conn.execute(
                    "SELECT user_id FROM notifications ORDER BY user_id"
                )
            ]
        assert addressed == ["alice", "carol"]

    async def test_an_unreadable_admin_list_still_alerts_the_recipient(
        self, tmp_path, monkeypatch,
    ):
        config = _config(tmp_path)
        monkeypatch.setattr(
            "istota.config.load_admin_users",
            lambda *a, **k: (_ for _ in ()).throw(OSError("no admins file")),
        )
        await _accepted_row(config)

        _disposition, _record, alerts = _billable(config)

        assert len(alerts) == 1
        with db.get_db(config.db_path) as conn:
            assert db.whatsapp_billing_block(conn) is not None

    async def test_an_empty_admin_list_does_not_fan_out(self, tmp_path, monkeypatch):
        # An empty admins file reads as "everyone is admin" to `Config.is_admin`,
        # and a row per user there would be a fan-out rather than an escalation.
        config = _config(tmp_path)
        config.users["carol"] = UserConfig()
        monkeypatch.setattr(
            "istota.config.load_admin_users", lambda *a, **k: set(),
        )
        await _accepted_row(config)

        _disposition, _record, alerts = _billable(config)

        assert len(alerts) == 1

    async def test_the_webhook_batch_pushes_the_billing_alert_off_whatsapp(
        self, tmp_path, monkeypatch,
    ):
        from istota.transport.whatsapp import webhook

        config = _config(tmp_path)
        config.users["alice"].routing = {"alert": "whatsapp,ntfy"}
        await _accepted_row(config)
        sent: list[tuple] = []
        monkeypatch.setattr(
            notifications, "send_notification",
            lambda cfg, uid, text, **kw: sent.append((uid, kw.get("surface"))) or True,
        )

        with db.get_db(config.db_path) as conn:
            results = webhook.handle_whatsapp_batch(
                conn, config,
                [_delivery(status="sent", billable=True)],
            )
        webhook.deliver_pending_alerts(config, results)

        assert sent and all("whatsapp" not in surface for _uid, surface in sent)


# ---------------------------------------------------------------------------
# The approved utility template
# ---------------------------------------------------------------------------


def _paid_template(tmp_path, **overrides):
    fields = dict(
        billing_policy="allow_paid",
        proactive_template=WhatsAppTemplateConfig(
            enabled=True, name="istota_result", language="en_US",
        ),
    )
    fields.update(overrides)
    return _config(tmp_path, **fields)


class TestTheTemplatePath:
    async def test_free_guard_never_sends_a_template(self, tmp_path):
        """The templates-disabled failure, held in two independent places.

        `load_config` refuses `proactive_template.enabled` under `free_guard`,
        so a file cannot express this — and a single validator standing
        between a free-biased deployment and a paid message is one place for
        the rule to be edited out of. `template_available` re-asserts the
        policy at the gate, and the whole config reads as invalid besides, so
        the send is refused twice over and reaches nobody either way.
        """
        config = _config(
            tmp_path,
            proactive_template=WhatsAppTemplateConfig(
                enabled=True, name="istota_result", language="en_US",
            ),
        )
        _bind(config, window=timedelta(hours=30))
        client = _FakeClient()

        assert template_available(config) is False
        record = await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="late",
            client=client,
        )

        # `unconfigured` rather than `window_closed`: the invalid combination
        # is caught by the gate's first rung, one above the window.
        assert record.status == "unconfigured"
        assert client.requests == []

    async def test_paid_mode_without_a_template_still_records_window_closed(
        self, tmp_path,
    ):
        config = _config(tmp_path, billing_policy="allow_paid")
        _bind(config, window=timedelta(hours=30))
        client = _FakeClient()

        record = await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="late",
            client=client,
        )

        assert record.status == "window_closed"
        assert client.requests == []

    async def test_a_closed_window_with_a_paid_template_sends_one(self, tmp_path):
        config = _paid_template(tmp_path)
        _bind(config, window=timedelta(hours=30))
        client = _FakeClient()

        record = await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice",
            text="the late answer", client=client,
        )

        assert record.status == "accepted"
        assert record.send_kind == "template"
        assert len(client.requests) == 1
        request = client.requests[0]
        assert request.kind == "template"
        assert request.template_name == "istota_result"
        assert request.template_language == "en_US"
        assert request.text == "the late answer"
        assert _rows(config, "task-result:1")[0]["send_kind"] == "template"

    async def test_the_template_parameter_is_flattened_and_capped(self, tmp_path):
        config = _paid_template(tmp_path)
        _bind(config, window=timedelta(hours=30))
        client = _FakeClient()

        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice",
            text="line one\n\nline two " + "x" * 2000, client=client,
        )

        body = client.requests[0].text
        assert "\n" not in body and "\t" not in body
        assert len(body) <= TEMPLATE_PARAMETER_LIMIT
        assert _rows(config, "task-result:1")[0]["body_chars"] == len(body)

    async def test_a_template_carries_no_quick_reply_buttons(self, tmp_path):
        # An approved template's buttons are Meta account state istota neither
        # creates nor can map to a confirmation id, so the question travels as
        # text and is answered by a typed YES or by `!confirm <id>`.
        config = _paid_template(tmp_path)
        _bind(config, window=timedelta(hours=30))
        client = _FakeClient()

        await deliver_whatsapp(
            config, logical_key="confirmation:1", user_id="alice",
            text="Proceed? Task #1. Reply YES or NO.", client=client,
            buttons=(("confirm:1:yes", "Yes"), ("confirm:1:no", "No")),
        )

        assert client.requests[0].buttons == ()

    async def test_an_open_window_still_sends_a_service_message_in_paid_mode(
        self, tmp_path,
    ):
        config = _paid_template(tmp_path)
        _bind(config)
        client = _FakeClient()

        record = await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="hi",
            client=client,
        )

        assert record.send_kind == "service"
        assert client.requests[0].kind == "service"

    async def test_a_template_attempt_does_not_consume_the_service_cap(
        self, tmp_path,
    ):
        """The cap is named for service attempts and counts only those.

        Stated as a test rather than left implicit, because it is the one place
        a reader might expect the number to bound *every* paid message. It does
        not: `allow_paid` is the operator's explicit acceptance of billing, and
        a template is only reachable there.
        """
        config = _paid_template(tmp_path, monthly_service_attempt_limit=1)
        _bind(config, window=timedelta(hours=30))
        client = _FakeClient()

        for index in range(3):
            record = await deliver_whatsapp(
                config, logical_key=f"task-result:{index}", user_id="alice",
                text="late", client=client,
            )
            assert record.status == "accepted"

        assert _claimed_rows(config, quota_month(config), kind="template") == 3
        assert _claimed_rows(config, quota_month(config)) == 0

    async def test_an_opt_out_outranks_the_template(self, tmp_path):
        config = _paid_template(tmp_path)
        _bind(config, window=timedelta(hours=30))
        with db.get_db(config.db_path) as conn:
            db.set_whatsapp_opt_out(conn, "alice", True)
        client = _FakeClient()

        record = await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="late",
            client=client,
        )

        assert record.status == "opted_out"
        assert client.requests == []


# ---------------------------------------------------------------------------
# Surface, registry and routing
# ---------------------------------------------------------------------------


class TestTheSurface:
    def test_the_capabilities_are_the_declared_ones(self, tmp_path):
        transport = WhatsAppTransport(_config(tmp_path))
        capabilities = transport.capabilities

        assert transport.name == "whatsapp"
        assert capabilities.supports_edit is False
        assert capabilities.supports_threading is False
        assert capabilities.supports_progress_ack is False
        assert capabilities.supports_typing is False
        assert capabilities.max_message_length is None
        assert capabilities.surface_class == "push"
        assert capabilities.user_routable is True
        assert capabilities.room_view is None
        assert capabilities.inbound_room_role == "member"
        assert capabilities.user_turn_mirror is None

    def test_private_chats_own_rooms_without_a_room_view(self):
        assert surfaces.room_role("whatsapp") == "member"
        assert surfaces.room_view("whatsapp") is None
        assert surfaces.user_turn_mirror("whatsapp") is None
        assert surfaces.is_room_member("whatsapp") is True
        assert surfaces.is_room_view("whatsapp") is False
        assert surfaces.origin_surface_for_source_type("whatsapp") == "whatsapp"

    def test_the_transport_is_registered_only_when_enabled(self, tmp_path):
        enabled = _config(tmp_path)
        disabled = _config(tmp_path, enabled=False)

        assert make_registry(enabled).get("whatsapp") is not None
        assert make_registry(disabled).get("whatsapp") is None
        assert "whatsapp" in make_registry(enabled).routable_names()

    def test_the_legacy_aliases_gain_nothing(self):
        assert parse_output_target("both") == [
            Destination("talk"), Destination("email"),
        ]
        assert parse_output_target("all") == [
            Destination("talk"), Destination("email"), Destination("ntfy"),
        ]
        assert parse_output_target("all,whatsapp") == [
            Destination("talk"), Destination("email"), Destination("ntfy"),
            Destination("whatsapp"),
        ]

    def test_a_bare_route_resolves_the_current_binding_and_an_explicit_one_does_not(
        self, tmp_path,
    ):
        config = _config(tmp_path)
        _bind(config)
        registry = make_registry(config)
        task = db.Task(1, "completed", "whatsapp", "alice", "hi")
        token = whatsapp_conversation_token("alice")

        assert resolve_delivery_plan(config, task, registry) == [
            Destination("whatsapp", token, "push")
        ]
        assert resolve_delivery_plan(
            config, replace(task, output_target="whatsapp:+15559999999"), registry,
        ) == [Destination("whatsapp", token, "push")]

    def test_the_origin_descriptor_is_the_bare_surface(self):
        task = db.Task(1, "completed", "whatsapp", "alice", "hi")

        assert origin_descriptor(task) == "whatsapp"

    def test_an_unresolvable_binding_keeps_the_destination(self, tmp_path):
        # Dropping it empties the plan, which discards a finished answer and
        # completes a WhatsApp-origin confirmation instead of parking it.
        config = _config(tmp_path)
        registry = make_registry(config)
        task = db.Task(1, "completed", "whatsapp", "alice", "hi", output_target="missing")

        plan = resolve_delivery_plan(config, task, registry)

        assert [d.surface for d in plan] == ["whatsapp"]

    def test_the_target_carries_no_meta_identifier(self, tmp_path):
        config = _config(tmp_path)
        _bind(config)
        transport = WhatsAppTransport(config)
        task = db.Task(1, "completed", "whatsapp", "alice", "hi")

        target = transport.resolve_target(task)

        assert target == whatsapp_conversation_token("alice")
        assert USER_BSUID not in (target or "")
        assert "1555" not in (target or "")


class TestConfiguredProbe:
    def test_a_bound_user_inside_the_window_is_configured(self, tmp_path):
        config = _config(tmp_path)
        _bind(config)

        assert is_whatsapp_configured(config, "alice") is True
        assert notifications.is_channel_configured(config, "alice", "whatsapp")

    @pytest.mark.parametrize("reason", ["disabled", "unbound", "opted_out", "blocked"])
    def test_every_gate_makes_the_user_unconfigured(self, tmp_path, reason):
        config = _config(tmp_path, enabled=reason != "disabled")
        if reason != "unbound":
            _bind(config)
        if reason == "opted_out":
            with db.get_db(config.db_path) as conn:
                db.set_whatsapp_opt_out(conn, "alice", True)
        if reason == "blocked":
            with db.get_db(config.db_path) as conn:
                db.block_whatsapp_billing(conn, "wamid.billable")

        assert is_whatsapp_configured(config, "alice") is False

    def test_a_closed_window_still_counts_as_configured(self, tmp_path):
        # The window is a per-send policy, not an enrollment fact: a user whose
        # window has closed is still routable, and the send records
        # `window_closed` and alerts. Answering False here would make
        # `heartbeat` skip the alert entirely.
        config = _config(tmp_path)
        _bind(config, window=timedelta(hours=30))

        assert is_whatsapp_configured(config, "alice") is True

    async def test_an_exhausted_cap_makes_the_user_unconfigured(self, tmp_path):
        # Unlike the window, the cap does not reopen on its own — the month has
        # to turn — so a route that would only ever record `budget_exhausted`
        # is not a route.
        config = _config(tmp_path, monthly_service_attempt_limit=1)
        _bind(config)
        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="a",
            client=_FakeClient(),
        )

        assert is_whatsapp_configured(config, "alice") is False

    async def test_an_exhausted_cap_with_a_paid_template_is_still_configured(
        self, tmp_path,
    ):
        config = _paid_template(tmp_path, monthly_service_attempt_limit=1)
        _bind(config)
        await deliver_whatsapp(
            config, logical_key="task-result:1", user_id="alice", text="a",
            client=_FakeClient(),
        )

        assert is_whatsapp_configured(config, "alice") is True


class TestTheAfterCommitReplies:
    """What a committed batch owes the sender, sent through the same ledger.

    Stage two computed these and delivered them nowhere; the seam is
    `deliver_event_responses`, which runs in the route's background task after
    the 200 has gone out. The payload builders come from the webhook suite
    rather than being written twice — the wire shapes are that file's subject.
    """

    @staticmethod
    def _run(config, payload, client, monkeypatch):
        from istota.transport.whatsapp.webhook import (
            deliver_event_responses,
            handle_whatsapp_batch,
            normalize_payload,
        )

        monkeypatch.setattr(
            "istota.transport.whatsapp.client.make_client", lambda _config: client,
        )
        events = normalize_payload(config, payload)
        with db.get_db(config.db_path) as conn:
            results = handle_whatsapp_batch(conn, config, events)
        return results, deliver_event_responses(config, results)

    async def test_help_is_answered_through_the_ledger(self, tmp_path, monkeypatch):
        from tests.test_whatsapp_webhook import (
            _contact, _payload, _text_message, _value,
        )

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        payload = _payload(_value(
            contacts=[_contact()],
            messages=[_text_message(message_id="wamid.help", text="HELP")],
        ))

        results, pending = self._run(config, payload, client, monkeypatch)
        await pending

        assert [r.disposition for r in results] == ["help"]
        assert len(client.requests) == 1
        assert "Send STOP" in client.requests[0].text
        assert _rows(config, "help:wamid.help")[0]["status"] == "accepted"

    async def test_the_stop_acknowledgement_survives_its_own_opt_out(
        self, tmp_path, monkeypatch,
    ):
        # The order is what makes this worth a test: the opt-out is written in
        # the same transaction, so by the time the ack is sent the binding it
        # is addressed to is already refusing sends.
        from tests.test_whatsapp_webhook import (
            _contact, _payload, _text_message, _value,
        )

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        payload = _payload(_value(
            contacts=[_contact()],
            messages=[_text_message(message_id="wamid.stop", text="STOP")],
        ))

        _results, pending = self._run(config, payload, client, monkeypatch)
        await pending

        assert len(client.requests) == 1
        assert _rows(config, "opt-out:wamid.stop")[0]["status"] == "accepted"
        with db.get_db(config.db_path) as conn:
            assert db.get_whatsapp_binding(conn, "alice").opted_out_at is not None

    async def test_an_unsupported_type_gets_one_fixed_reply(
        self, tmp_path, monkeypatch,
    ):
        from tests.test_whatsapp_webhook import _contact, _payload, _value

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        # A document rather than an image: an image is the one media type this
        # surface reads, and one whose file never staged earns the
        # media-failed reply instead — a different sentence, tested in
        # `tests/test_whatsapp_cloud_media.py`.
        document = {
            "id": "wamid.doc",
            "from": USER_BSUID,
            "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
            "type": "document",
            "document": {"id": "media-1", "caption": "what is this"},
        }
        payload = _payload(_value(contacts=[_contact()], messages=[document]))

        _results, pending = self._run(config, payload, client, monkeypatch)
        await pending

        assert len(client.requests) == 1
        assert "not supported yet" in client.requests[0].text
        # The caption is not treated as a request, and nothing downloads media.
        with db.get_db(config.db_path) as conn:
            assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0

    async def test_a_redelivered_batch_sends_nothing_a_second_time(
        self, tmp_path, monkeypatch,
    ):
        from tests.test_whatsapp_webhook import (
            _contact, _payload, _text_message, _value,
        )

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        payload = _payload(_value(
            contacts=[_contact()],
            messages=[_text_message(message_id="wamid.help", text="HELP")],
        ))

        _first, pending = self._run(config, payload, client, monkeypatch)
        await pending
        second, pending_again = self._run(config, payload, client, monkeypatch)
        await pending_again

        assert [r.disposition for r in second] == ["duplicate"]
        assert len(client.requests) == 1
        assert len(_rows(config)) == 1

    async def test_a_command_reply_is_sent_exactly_once(self, tmp_path, monkeypatch):
        """The double-send this surface is one accident away from.

        `commands.dispatch` pushes its own result through the registry for any
        **push** transport, and WhatsApp is one — so a `!command` could be
        delivered by `_deliver_result` *and* again by the ledger under
        `command:<message id>`, as two separately billed messages. What stops
        it is that `WhatsAppTransport.send_record` resolves the user from the
        task alone: `dispatch` passes the conversation token as the target and
        no task, so nobody is resolved and nothing is sent. That is structural
        — the token is a one-way hash of the user id and cannot be turned back
        into one — but it is invisible at either call site, so it is pinned.
        """
        from tests.test_whatsapp_webhook import (
            _contact, _payload, _text_message, _value,
        )

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        payload = _payload(_value(
            contacts=[_contact()],
            messages=[_text_message(message_id="wamid.cmd", text="!help")],
        ))

        results, pending = self._run(config, payload, client, monkeypatch)
        await pending

        assert [r.disposition for r in results] == ["command"]
        assert len(client.requests) == 1
        assert [row["logical_key"] for row in _rows(config)] == ["command:wamid.cmd"]

    async def test_an_ordinary_task_owes_no_immediate_reply(
        self, tmp_path, monkeypatch,
    ):
        # The answer arrives when the task finishes, through the scheduler's
        # own leg. A reply here would be a second billed message saying nothing.
        from tests.test_whatsapp_webhook import (
            _contact, _payload, _text_message, _value,
        )

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        payload = _payload(_value(
            contacts=[_contact()],
            messages=[_text_message(message_id="wamid.task", text="check backups")],
        ))

        results, pending = self._run(config, payload, client, monkeypatch)
        await pending

        assert [r.disposition for r in results] == ["task"]
        assert client.requests == []
        assert _rows(config) == []


class TestSchedulerDelivery:
    """The scheduler's own leg, driven through `process_one_task`.

    The two arms that had no coverage anywhere else: a completed WhatsApp task
    delivering its result once through the ledger, and a WhatsApp-origin
    confirmation parking with a prompt carrying Yes and No buttons. Both go
    through `send_record` rather than `deliver`, because `Transport.deliver`
    returns a message id WhatsApp has none of and would discard the record the
    owed-confirmation arm reads.
    """

    def test_a_confirmation_is_sized_for_whichever_send_may_carry_it(
        self, tmp_path,
    ):
        """The question is sized before anybody knows which object carries it.

        A confirmation prompt is trimmed in the scheduler so the trailing
        `Task #N. Reply YES or NO.` survives — that sentence is the address
        `!confirm <id>` and a typed YES are answered at. With a paid template
        configured the same body may go out as a 900-character template
        parameter instead of a 1,024-character interactive body, and the
        window is not known here, so the smaller budget is the only one that
        cannot lose the sentence.
        """
        from istota.scheduler import _whatsapp_confirmation_body

        long_answer = "w " * 1200
        plain = _whatsapp_confirmation_body(_config(tmp_path), long_answer, 7)
        templated = _whatsapp_confirmation_body(
            _paid_template(tmp_path / "t"), long_answer, 7,
        )

        assert plain.endswith("Task #7. Reply YES or NO.")
        assert templated.endswith("Task #7. Reply YES or NO.")
        assert len(plain) <= WHATSAPP_INTERACTIVE_BODY_LIMIT
        assert len(templated) <= TEMPLATE_PARAMETER_LIMIT
        assert render_template_parameter(templated).endswith(
            "Task #7. Reply YES or NO."
        )

    def test_a_declared_action_survives_the_trim_with_the_task_id(self, tmp_path):
        """#1345: the line saying what YES does is kept with the address, and a
        long one is shortened rather than crowding out the question."""
        from istota.rooms.private_replies import whatsapp_confirmation_body
        from istota.scheduler import _whatsapp_confirmation_body

        long_answer = "w " * 1200
        short = _whatsapp_confirmation_body(
            _paid_template(tmp_path / "t"), long_answer, 7, action="Delete the five files",
        )
        assert short.endswith("\n\nApproval asked for: Delete the five files\n"
                              "Task #7. Reply YES or NO.")
        assert len(short) <= TEMPLATE_PARAMETER_LIMIT
        assert render_template_parameter(short).endswith("Task #7. Reply YES or NO.")

        long_action = _whatsapp_confirmation_body(
            _config(tmp_path), long_answer, 7, action="x" * 500,
        )
        line = long_action.split("\n\n")[-1].splitlines()[0]
        assert line.startswith("Approval asked for: xxx") and line.endswith("…")
        assert len(line) < 250
        assert len(long_action) <= WHATSAPP_INTERACTIVE_BODY_LIMIT

        private = whatsapp_confirmation_body(long_answer, 7, bare=True,
                                             action="Delete the five files")
        assert private.endswith("\n\nApproval asked for: Delete the five files\n"
                                "Reply YES or NO")

    @staticmethod
    def _task(config, monkeypatch, client, answer):
        monkeypatch.setattr(
            "istota.transport.whatsapp.client.make_client", lambda _config: client,
        )
        monkeypatch.setattr(
            "istota.scheduler.execute_task",
            lambda *_args, **_kwargs: (True, answer, None, None),
        )
        with db.get_db(config.db_path) as conn:
            return db.create_task(
                conn, prompt="check", user_id="alice", source_type="whatsapp",
                conversation_token=whatsapp_conversation_token("alice"),
                output_target="whatsapp",
            )

    @staticmethod
    def _phone_room(config, *, extra_member=None):
        with db.get_db(config.db_path) as conn:
            token = db.register_room(conn, None, "alice", origin="whatsapp").token
            db.add_room_binding(
                conn, token, "whatsapp", whatsapp_conversation_token("alice"),
            )
            if extra_member:
                db.add_room_member(conn, token, extra_member)
        return token

    @staticmethod
    def _turns(config, task_id):
        with db.get_db(config.db_path) as conn:
            return [tuple(r) for r in conn.execute(
                "SELECT room_token, role, body FROM messages WHERE task_id = ? "
                "AND role != 'user' ORDER BY id", (task_id,),
            )]

    @pytest.mark.parametrize("room_exists", [False, True])
    def test_an_explicit_push_lands_in_the_private_room_only_when_it_exists(
        self, tmp_path, monkeypatch, room_exists,
    ):
        from istota.scheduler import process_one_task

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        task_id = self._task(config, monkeypatch, client, "Nightly summary.")
        token = self._phone_room(config) if room_exists else None
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "UPDATE tasks SET source_type = 'scheduled', conversation_token = NULL "
                "WHERE id = ?", (task_id,),
            )

        assert process_one_task(config) == (task_id, True)

        assert [r.text for r in client.requests] == ["Nightly summary."]
        assert self._turns(config, task_id) == (
            [(token, "assistant", "Nightly summary.")] if room_exists else []
        )
        with db.get_db(config.db_path) as conn:
            assert conn.execute("SELECT count(*) FROM rooms").fetchone()[0] == int(room_exists)

    def test_an_explicit_push_never_lands_in_a_room_another_human_reads(
        self, tmp_path, monkeypatch,
    ):
        from istota.scheduler import process_one_task

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        task_id = self._task(config, monkeypatch, client, "Nightly summary.")
        self._phone_room(config, extra_member="bob")
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "UPDATE tasks SET source_type = 'scheduled', conversation_token = NULL "
                "WHERE id = ?", (task_id,),
            )

        assert process_one_task(config) == (task_id, True)
        # The planner already refuses the leg into a shared room; the transcript
        # write must not reach it on its own either.
        assert self._turns(config, task_id) == []

    def test_an_unreachable_group_turn_never_lands_in_the_private_room(
        self, tmp_path, monkeypatch,
    ):
        # An archived group's planned channel is None; that must not read as
        # the member's own chat, or a group answer lands in a private transcript.
        from istota.scheduler import process_one_task

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        task_id = self._task(config, monkeypatch, client, "Group answer.")
        private = self._phone_room(config)
        with db.get_db(config.db_path) as conn:
            group = db.register_room(conn, None, "alice", origin="whatsapp").token
            db.add_room_binding(conn, group, "whatsapp", "120363000000000001@g.us")
            db.set_room_archived(conn, group, True)
            conn.execute(
                "UPDATE tasks SET conversation_token = ? WHERE id = ?", (group, task_id),
            )

        assert process_one_task(config) == (task_id, True)

        assert client.requests == []
        with db.get_db(config.db_path) as conn:
            assert conn.execute(
                "SELECT count(*) FROM messages WHERE room_token = ?", (private,),
            ).fetchone()[0] == 0

    @pytest.mark.parametrize("source_type", ["whatsapp", "scheduled"])
    def test_a_window_closed_send_still_writes_its_one_row(
        self, tmp_path, monkeypatch, source_type,
    ):
        from istota.scheduler import process_one_task

        config = _config(tmp_path)
        _bind(config, window=timedelta(hours=30))
        client = _FakeClient()
        task_id = self._task(config, monkeypatch, client, "Nightly summary.")
        token = self._phone_room(config)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "UPDATE tasks SET source_type = ?, conversation_token = ? WHERE id = ?",
                (source_type, token if source_type == "whatsapp" else None, task_id),
            )

        assert process_one_task(config) == (task_id, True)

        assert client.requests == []
        assert [row["status"] for row in _rows(config)] == ["window_closed"]
        assert self._turns(config, task_id) == [(token, "assistant", "Nightly summary.")]

    @pytest.mark.parametrize("room_exists", [False, True])
    def test_a_completed_task_delivers_once_through_the_ledger(
        self, tmp_path, monkeypatch, room_exists,
    ):
        from istota.scheduler import process_one_task

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        task_id = self._task(config, monkeypatch, client, "Finished the check.")

        with db.get_db(config.db_path) as conn:
            if room_exists:
                token = db.register_room(conn, None, "alice", origin="whatsapp").token
                db.add_room_binding(conn, token, "whatsapp", whatsapp_conversation_token("alice"))
                conn.execute("UPDATE tasks SET conversation_token = ? WHERE id = ?", (token, task_id))

        assert process_one_task(config) == (task_id, True)

        assert [r.text for r in client.requests] == ["Finished the check."]
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, task_id).status == "completed"
            turns = conn.execute(
                "SELECT room_token, body FROM messages WHERE role = 'assistant' AND task_id = ?",
                (task_id,),
            ).fetchall()
            assert [tuple(row) for row in turns] == ([(token, "Finished the check.")] if room_exists else [])
            # Delivering an old task without a room must not mint one.
            for table in ("rooms", "room_bindings"):
                assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == int(room_exists)
        assert [row["logical_key"] for row in _rows(config)] == [
            f"task-result:{task_id}"
        ]

    async def test_a_long_question_keeps_the_task_id_it_is_answered_at(
        self, tmp_path, monkeypatch,
    ):
        # The truncation the interactive limit forces has to cut the question,
        # never the sentence: the task id is the address `!confirm <id>` and a
        # typed YES resolve against, and the only route left on a client that
        # renders no buttons.
        from istota.scheduler import process_one_task

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        task_id = self._task(
            config, monkeypatch, client,
            "Should I proceed? " + ("detail " * 400),
        )

        assert process_one_task(config) == (task_id, True)

        request = client.requests[0]
        assert len(request.text) <= 1024
        assert request.text.endswith(f"Task #{task_id}. Reply YES or NO.")

    @pytest.mark.parametrize("answer, status, kept", [
        ("I need your confirmation before deleting the file.", "pending_confirmation", True),
        ("Done.", "completed", False),
    ], ids=["parked", "completed"])
    def test_a_transcribed_voice_note_goes_only_when_the_task_completes(
        self, tmp_path, monkeypatch, answer, status, kept,
    ):
        # ISSUE-611: a parked task's confirmed re-run transcribes from the file
        # again, so only completion deletes it. The completed case is the
        # control that this setup can delete at all.
        from istota.scheduler import process_one_task

        config = _config(tmp_path)
        config.workspace_path = tmp_path / "mount"
        note = config.workspace_path / "Users" / "alice" / "inbox" / "whatsapp_v.ogg"
        note.parent.mkdir(parents=True)
        note.write_bytes(b"OggS")
        _bind(config)
        client = _FakeClient()
        monkeypatch.setattr(
            "istota.transport.whatsapp.client.make_client", lambda _config: client,
        )

        def fake_exec(task, *_args, **_kwargs):
            task.transcribed_audio = {p: "hello" for p in task.attachments or []}
            return (True, answer, None, None)

        monkeypatch.setattr("istota.scheduler.execute_task", fake_exec)
        with db.get_db(config.db_path) as conn:
            task_id = db.create_task(
                conn, prompt="Voice message (see attached audio).",
                user_id="alice", source_type="whatsapp",
                conversation_token=whatsapp_conversation_token("alice"),
                output_target="whatsapp",
                attachments=["/Users/alice/inbox/whatsapp_v.ogg"],
            )

        assert process_one_task(config) == (task_id, True)

        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, task_id).status == status
        assert note.exists() is kept

    def test_a_confirmation_parks_and_carries_yes_and_no_buttons(
        self, tmp_path, monkeypatch,
    ):
        from istota.scheduler import process_one_task

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        task_id = self._task(
            config, monkeypatch, client,
            "I need your confirmation before deleting the file.",
        )

        assert process_one_task(config) == (task_id, True)

        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, task_id).status == "pending_confirmation"
            notification_id = conn.execute(
                "SELECT id FROM notifications WHERE source = 'confirmation'"
            ).fetchone()[0]
        assert len(client.requests) == 1
        request = client.requests[0]
        # The buttons carry the answer; the sentence carries the task id, which
        # is what makes `!confirm <id>` and a typed YES work on a client that
        # renders no buttons. The callback data holds the id and the choice and
        # nothing else — never an authorization secret.
        assert request.buttons == (
            (f"confirm:{task_id}:yes", "Yes"), (f"confirm:{task_id}:no", "No"),
        )
        assert f"Task #{task_id}. Reply YES or NO." in request.text
        assert len(request.text) <= 1024
        assert [row["logical_key"] for row in _rows(config)] == [
            f"confirmation:{notification_id}"
        ]

    def test_a_newer_job_question_in_the_chat_does_not_turn_off_the_bare_answer(
        self, tmp_path, monkeypatch,
    ):
        # #1129: a bare YES reaches this question past a job's question parked
        # in the chat, so the body must still ask for one. The job's question
        # was never sent here and counts for nothing.
        from istota.scheduler import process_one_task

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        task_id = self._task(
            config, monkeypatch, client,
            "I need your confirmation before deleting the file.",
        )
        with db.get_db(config.db_path) as conn:
            job = db.create_task(
                conn, prompt="nightly", user_id="alice", source_type="scheduled",
                conversation_token=whatsapp_conversation_token("alice"),
                queue="background",
            )
            db.set_task_confirmation(conn, job, "Send the summary?")
            conn.execute("UPDATE tasks SET created_at = datetime('now', '+1 minute') "
                         "WHERE id = ?", (job,))

        assert process_one_task(config, user_id="alice") == (task_id, True)

        (request,) = client.requests
        assert f"Task #{task_id}. Reply YES or NO." in request.text
        assert "!confirm" not in request.text

    def test_a_prompt_never_claims_the_task_result_key_when_no_row_is_written(
        self, tmp_path, monkeypatch,
    ):
        # A pin, not a regression test: this arm already had its fallback
        # before ISSUE-489, so it passed unchanged against the pre-fix tree —
        # the SMS sibling in `tests/test_sms_core.py` is the one that went red.
        # It is here to hold the assignment now that it has been hoisted out of
        # `if _own_origin_whatsapp:`; re-gating it turns this red and leaves
        # every other WhatsApp test green.
        from istota import confirmations
        from istota.scheduler import process_one_task

        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        monkeypatch.setattr(
            "istota.scheduler.confirmation_source.write",
            lambda *_args, **_kwargs: None,
        )
        task_id = self._task(
            config, monkeypatch, client,
            "I need your confirmation before deleting the file.",
        )

        assert process_one_task(config) == (task_id, True)
        assert [row["logical_key"] for row in _rows(config)] == [
            _fallback_key(task_id)
        ]

        # The user taps Yes, and the answer has to arrive.
        monkeypatch.setattr(
            "istota.scheduler.execute_task",
            lambda *_args, **_kwargs: (True, "Deleted the file.", None, None),
        )
        with db.get_db(config.db_path) as conn:
            confirmations.apply_answer(
                conn, db.get_task(conn, task_id),
                confirmations.Answer(approve=True, trust_sender=False),
            )
            conn.commit()
        assert process_one_task(config) == (task_id, True)

        assert client.requests[-1].text == "Deleted the file."
        assert [row["logical_key"] for row in _rows(config)] == [
            _fallback_key(task_id), f"task-result:{task_id}",
        ]

    def test_a_blocked_confirmation_still_reaches_the_user_off_whatsapp(
        self, tmp_path, monkeypatch,
    ):
        # The owed debt: the park withholds the notification because the
        # WhatsApp prompt was going to carry the question, so a send that never
        # reached Meta would leave it pushed nowhere and the task parked until
        # `expire_stale_confirmations` kills it two hours later.
        from istota.scheduler import process_one_task

        config = _config(tmp_path)
        _bind(config, window=timedelta(hours=30))
        client = _FakeClient()
        task_id = self._task(
            config, monkeypatch, client,
            "I need your confirmation before deleting the file.",
        )
        # The push itself is asserted on the call rather than on
        # `last_delivered_at`: this user has no configured destination, so a
        # real push reaches nobody and stamps nothing, and the question under
        # test is whether the scheduler owed it back at all.
        pushed = []
        monkeypatch.setattr(
            "istota.scheduler.deliver_pending",
            lambda _config, results: pushed.extend(
                r for r in results if r is not None
            ),
        )

        assert process_one_task(config) == (task_id, True)

        assert client.requests == []
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, task_id).status == "pending_confirmation"
            sources = [
                row[0] for row in conn.execute("SELECT source FROM notifications")
            ]
        assert "confirmation" in sources
        assert pushed, "the withheld confirmation was never owed back"
        # No room shows a WhatsApp question (#635), so the push is not
        # confined to ntfy and email.
        assert [r.room_free for r in pushed] == [False]
        assert [r.skip_surfaces for r in pushed] == [("whatsapp",)]
        # The blocked prompt is recorded, so a retry cannot send it twice.
        assert [row["status"] for row in _rows(config)] == ["window_closed"]


class TestTheNotificationLeg:
    async def test_a_notification_routed_to_whatsapp_goes_through_the_ledger(
        self, tmp_path, monkeypatch,
    ):
        config = _config(tmp_path)
        _bind(config)
        client = _FakeClient()
        monkeypatch.setattr(
            "istota.transport.whatsapp.client.make_client", lambda _config: client,
        )

        sent = await asyncio.to_thread(
            notifications.send_notification,
            config, "alice", "the alert body",
            surface="whatsapp", title="Alert", reference_id="alert:1",
        )

        assert sent is True
        assert len(client.requests) == 1
        assert _rows(config, "alert:1")[0]["status"] == "accepted"

    @pytest.mark.parametrize("window", [timedelta(), timedelta(hours=30)])
    async def test_a_notification_lands_once_in_the_private_room_whatever_the_send(
        self, tmp_path, monkeypatch, window,
    ):
        # A closed window blocks the send and still leaves the readable copy.
        config = _config(tmp_path)
        _bind(config, window=window)
        client = _FakeClient()
        monkeypatch.setattr(
            "istota.transport.whatsapp.client.make_client", lambda _config: client,
        )
        with db.get_db(config.db_path) as conn:
            token = db.register_room(conn, None, "alice", origin="whatsapp").token
            db.add_room_binding(
                conn, token, "whatsapp", whatsapp_conversation_token("alice"),
            )

        for _ in range(2):
            await asyncio.to_thread(
                notifications.send_notification,
                config, "alice", "Alert\n\nthe alert body",
                surface="whatsapp", title="Alert", reference_id="alert:2",
            )

        assert len(client.requests) == (1 if window == timedelta() else 0)
        with db.get_db(config.db_path) as conn:
            rows = [tuple(r) for r in conn.execute(
                "SELECT room_token, role, title, body, origin_surface FROM messages"
            )]
        assert rows == [(token, "system", "Alert", "the alert body", "whatsapp")]
