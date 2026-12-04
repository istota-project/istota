"""A reopened notification is delivered again on SMS and WhatsApp (#1097).

A reopen keeps the row's id, and the phone ledgers are keyed on the
reference, so `notification:<id>` found the first send's settled row and
returned it without calling the provider, while the bell stamped it delivered.
"""

from istota import db
from istota.notifications import store
from istota.transport.sms.providers._types import SmsSendResult

from tests.test_sms_core import _adapter, _config, _providers


def _raise(config):
    with db.get_db(config.db_path) as conn:
        result = store.write_notification(
            conn, "alice", source="cron_job", dedup_key="job:7",
            title="Scheduled job paused", body="nightly-backup failed 5 times",
            object_type="scheduled_job", object_id="7",
        )
    store.deliver_pending(config, [result])
    return result


def _resolve(config, notification_id):
    with db.get_db(config.db_path) as conn:
        conn.execute(
            "UPDATE notifications SET state = 'resolved', resolved_at = ? WHERE id = ?",
            (db.iso_utc_now(), notification_id),
        )


def test_a_reopened_notification_is_texted_again(tmp_path, monkeypatch):
    calls = []
    config = _config(tmp_path)
    config.users["alice"].routing = {"alert": "sms"}
    providers = _providers(_adapter(
        lambda req: calls.append(req.text) or SmsSendResult(f"m{len(calls)}", "accepted", 1)
    ))
    monkeypatch.setattr(
        "istota.transport.sms.providers.registry.make_provider_registry",
        lambda _config: providers,
    )

    first = _raise(config)
    _resolve(config, first.notification_id)
    second = _raise(config)

    assert second.notification_id == first.notification_id
    assert second.deliver is True
    assert len(calls) == 2, calls


def test_a_repeat_while_open_is_not_sent_twice(tmp_path, monkeypatch):
    calls = []
    config = _config(tmp_path)
    config.users["alice"].routing = {"alert": "sms"}
    providers = _providers(_adapter(
        lambda req: calls.append(req.text) or SmsSendResult(f"m{len(calls)}", "accepted", 1)
    ))
    monkeypatch.setattr(
        "istota.transport.sms.providers.registry.make_provider_registry",
        lambda _config: providers,
    )

    first = _raise(config)
    # The same delivery retried (a crash before the stamp) keeps its reference.
    store.deliver_pending(config, [first])
    assert len(calls) == 1, calls


def test_the_episode_survives_the_hand_off_to_the_daemon(tmp_path):
    config = _config(tmp_path)
    with db.get_db(config.db_path) as conn:
        first = store.write_notification(
            conn, "alice", source="cron_job", dedup_key="job:7", title="t", body="b",
            object_type="scheduled_job", object_id="7",
        )
        conn.execute(
            "UPDATE notifications SET state = 'resolved', resolved_at = ? WHERE id = ?",
            (db.iso_utc_now(), first.notification_id),
        )
        reopened = store.write_notification(
            conn, "alice", source="cron_job", dedup_key="job:7", title="t", body="b",
            object_type="scheduled_job", object_id="7",
        )
        store.hand_to_daemon(conn, [reopened])
    taken = store._take_handoffs(config)
    assert [store.delivery_reference(r) for r in taken] == [store.delivery_reference(reopened)]
    assert store.delivery_reference(reopened) != store.delivery_reference(first)


def test_an_alert_pushed_off_its_surface_is_sent_again_when_it_reopens(tmp_path, monkeypatch):
    # `push_off_surface` keyed its send `<prefix>:<id>`, so the Baileys
    # session-down alert reached an SMS route once and never again (#1097).
    from istota.transport._alerts import push_off_surface

    calls = []
    config = _config(tmp_path)
    config.users["alice"].routing = {"alert": "sms"}
    providers = _providers(_adapter(
        lambda req: calls.append(req.text) or SmsSendResult(f"m{len(calls)}", "accepted", 1)
    ))
    monkeypatch.setattr(
        "istota.transport.sms.providers.registry.make_provider_registry",
        lambda _config: providers,
    )

    def outage():
        with db.get_db(config.db_path) as conn:
            raised = store.write_notification(
                conn, "alice", source="task_alert", dedup_key="whatsapp-session-down",
                title="WhatsApp is disconnected", body="Re-pair it.",
            )
        assert push_off_surface(
            config, raised, exclude_surface="whatsapp",
            reference_prefix="istota:whatsapp:baileys",
        )
        return raised

    first = outage()
    _resolve(config, first.notification_id)
    outage()
    assert len(calls) == 2, calls
