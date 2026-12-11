"""Group briefing routes use real sessions and current group roles."""
from uuid import uuid4

from istota import db
from istota.briefings import group_store as store
from tests.test_group_routes import configured as _configured, client as _client, session, BASE
from tests.test_group_briefing_store import payload, NOW

configured = _configured
client = _client

ROOT = BASE + "/groups/family/briefings"


async def create(client):
    response = await client.post(ROOT, json={**payload(enabled=False, channel="in_app"), "revision": 0})
    assert response.status_code == 200, response.text
    return response.json()


async def publish(client, configured):
    definition = await create(client)
    response = await client.put(ROOT + "/daily", json={**payload(channel="in_app"), "revision": definition["revision"]})
    assert response.status_code == 200, response.text
    with db.get_db(configured._config.db_path) as conn:
        run = store.enqueue_run(conn, configured._config, definition["id"], actor_id="alice", request_id=str(uuid4()), now=NOW)
        claim = store.claim_run(conn, run_id=run["id"], now=NOW)
        run = store.publish_run(conn, configured._config, run["id"], claim["attempt_token"], subject="Edition", body_md="PRIVATE EDITION", now=NOW)
    return definition, run


async def test_owner_succession_revision_and_creator_has_no_authority(client, configured):
    definition, run = await publish(client, configured)
    saved = {**payload(channel="in_app"), "revision": 2}
    assert (await client.put(ROOT + "/daily", json=saved)).status_code == 200
    assert (await client.put(ROOT + "/daily", json=saved)).status_code == 409
    assert (await client.put(BASE + "/groups/family/members/bob", json={"revision": 0, "role": "owner"})).status_code == 200
    assert (await client.put(BASE + "/groups/family/members/alice", json={"revision": 1, "role": "member"})).status_code == 200
    for path, body in [("/daily", saved), ("/daily/runs", {"request_id": str(uuid4()), "mode": "publish"}),
                       (f"/daily/runs/{run['id']}/retry", {})]:
        method = "PUT" if path == "/daily" else "POST"
        assert (await client.request(method, ROOT + path, json=body)).status_code == 403
    session(client, configured, "bob")
    current = (await client.get(ROOT + "/daily")).json()
    assert current["id"] == definition["id"] and current["created_by"] == "alice"
    assert (await client.put(ROOT + "/daily", json={**saved, "revision": current["revision"]})).status_code == 200
    assert (await client.get(ROOT + f"/daily/runs/{run['id']}")).json()["body_md"] == "PRIVATE EDITION"
    assert (await client.post(ROOT + f"/daily/runs/{run['id']}/retry", json={})).status_code == 200
    session(client, configured, "admin")
    assert (await client.get(ROOT)).status_code == 404
    assert (await client.put(ROOT + "/daily", json=saved)).status_code == 404


async def test_member_reader_download_preferences_and_status_are_scoped(client, configured):
    _, run = await publish(client, configured)
    preview = await client.post(ROOT + "/daily/runs", json={"request_id": str(uuid4()), "mode": "preview"})
    assert preview.status_code == 200
    session(client, configured, "bob")
    edition = (await client.get(ROOT + f"/daily/runs/{run['id']}")).json()
    assert edition["scope"] == "group" and edition["body_md"] == "PRIVATE EDITION"
    assert not {"snapshot", "research", "attempt_token", "usage"} & edition.keys()
    assert "generation" not in (await client.get(ROOT + "/daily")).json()
    assert (await client.get(ROOT + f"/daily/runs/{preview.json()['id']}")).status_code == 404
    download = await client.get(ROOT + f"/daily/runs/{run['id']}/download")
    assert download.status_code == 200 and "PRIVATE EDITION" in download.text
    assert "attachment" in download.headers["content-disposition"]
    delivery = (await client.get(ROOT + f"/daily/runs/{run['id']}/delivery")).json()
    assert {row["user_id"] for row in delivery["recipients"]} == {"bob"}
    assert "destination_json" not in str(delivery)
    assert (await client.put(ROOT + "/daily/delivery", json={"outbound_muted": True, "in_app_muted": True})).status_code == 200
    assert (await client.put(BASE + "/groups/family/briefing-delivery", json={"outbound_muted": True, "in_app_muted": False})).status_code == 200
    with db.get_db(configured._config.db_path) as conn:
        db.end_group_membership(conn, "family", "bob", ended_by="alice")
    assert (await client.get(ROOT + f"/daily/runs/{run['id']}/download")).status_code == 404


async def test_targets_csrf_body_limits_and_disabled_draft(client, configured):
    response = await client.get(BASE + "/briefings/targets")
    assert response.status_code == 200
    target = next(t for t in response.json()["targets"] if t.get("group_id") == "family")
    assert target["member_count"] == 2 and target["capabilities"]["author_briefings"]
    assert (await client.post(ROOT, json={**payload(), "revision": 0}, headers={"origin": "https://other.example.com"})).status_code == 403
    assert (await client.post(ROOT, content="x" * 70000)).status_code == 413
    assert (await client.post(ROOT, json={**payload(), "revision": 0})).status_code == 422
    await create(client)
    session(client, configured, "bob")
    assert (await client.post(ROOT, json={**payload(enabled=False), "revision": 0})).status_code == 403
    client.cookies.clear()
    assert (await client.get(ROOT)).status_code == 401


async def test_in_app_notification_is_atomic_private_and_loses_access(client, configured):
    from istota.briefings.group_delivery import queue_deliveries
    from istota.notifications import store as notifications
    _, run = await publish(client, configured)
    with db.get_db(configured._config.db_path) as conn:
        queue_deliveries(conn, configured._config, now=NOW)
        queue_deliveries(conn, configured._config, now=NOW)
        rows = conn.execute("SELECT * FROM notifications WHERE source='group_briefing'").fetchall()
        assert len(rows) == 2
        assert "PRIVATE EDITION" not in str([dict(row) for row in rows])
        assert all(row["state"] == "sent" for row in store.list_recipients(conn, run["id"]))
        views, total = notifications.list_open(configured._config, conn, "bob")
        assert total == 1
        db.end_group_membership(conn, "family", "bob", ended_by="alice")
        views, total = notifications.list_open(configured._config, conn, "bob")
        assert total == 0


async def test_a_read_edition_leaves_the_bell_and_the_badge(client, configured):
    """Reading an edition closes the reader's bell row for it, and nobody else's (ISSUE-1203)."""
    from istota.briefings.group_delivery import queue_deliveries
    from istota.notifications import store as notifications
    from istota.push.preferences import push_badge_count
    _, run = await publish(client, configured)
    with db.get_db(configured._config.db_path) as conn:
        queue_deliveries(conn, configured._config, now=NOW)
        assert notifications.counts(conn, "bob")["open"] == 1
    session(client, configured, "bob")
    # The delivery ledger is not the edition: looking at it closes nothing.
    assert (await client.get(ROOT + f"/daily/runs/{run['id']}/delivery")).status_code == 200
    with db.get_db(configured._config.db_path) as conn:
        assert notifications.counts(conn, "bob")["open"] == 1
    response = await client.get(ROOT + f"/daily/runs/{run['id']}")
    assert response.status_code == 200, response.text
    assert response.json()["body_md"] == "PRIVATE EDITION"
    with db.get_db(configured._config.db_path) as conn:
        views, total = notifications.list_open(configured._config, conn, "bob")
        assert total == 0
        assert notifications.counts(conn, "bob")["open"] == 0
        assert push_badge_count(conn, "bob") == 0
        closed = conn.execute("SELECT state, resolved_by FROM notifications WHERE source='group_briefing' "
                              "AND user_id='bob'").fetchone()
        assert (closed["state"], closed["resolved_by"]) == ("resolved", "edition_read")
        assert notifications.counts(conn, "alice")["open"] == 1
    # A second read is a no-op, not a failure.
    assert (await client.get(ROOT + f"/daily/runs/{run['id']}")).status_code == 200


async def test_an_edition_read_closes_its_row_after_a_write_lands_mid_read(client, configured):
    """The close is not lost to a write committed after the reader's snapshot began."""
    from istota.briefings import group_service
    from istota.briefings.group_delivery import queue_deliveries
    from istota.notifications import store as notifications
    _, run = await publish(client, configured)
    path = configured._config.db_path
    with db.get_db(path) as conn:
        queue_deliveries(conn, configured._config, now=NOW)
    with db.get_db(path) as conn:
        conn.execute("BEGIN")
        conn.execute("SELECT 1 FROM notifications").fetchall()
        with db.get_db(path) as other:
            other.execute("UPDATE notifications SET updated_at = updated_at WHERE user_id = 'alice'")
        view = group_service.read_edition(conn, configured._config, "bob", "family", "daily", run["id"])
        assert view["body_md"] == "PRIVATE EDITION"
    with db.get_db(path) as conn:
        assert notifications.counts(conn, "bob")["open"] == 0


async def test_retention_prunes_terminal_ledger_but_preserves_uncertain(client, configured):
    from datetime import timedelta
    _, run = await publish(client, configured)
    with db.get_db(configured._config.db_path) as conn:
        conn.execute("UPDATE group_briefing_recipients SET state='uncertain' WHERE run_id=?", (run["id"],))
        conn.commit()
        assert store.prune_runs(conn, retention_days=90, now=NOW + timedelta(days=91)) == 0
        conn.execute("UPDATE group_briefing_recipients SET state='sent' WHERE run_id=?", (run["id"],))
        conn.commit()
        assert store.prune_runs(conn, retention_days=90, now=NOW + timedelta(days=91)) == 1
        assert store.get_run(conn, run["id"]) is None
        assert store.list_recipients(conn, run["id"]) == []
        assert store.list_definitions(conn, "family")


async def test_source_owner_approval_revision_and_retained_history(client, configured, tmp_path):
    from tests.test_briefing_source_grants import payload as contribution_payload
    from istota.notifications import store as notifications
    config = configured._config
    config.workspace_path = tmp_path / "workspace"
    raw = contribution_payload(channel="in_app")
    response = await client.post(ROOT, json={**raw, "revision": 0})
    assert response.status_code == 200, response.text
    url = ROOT + "/daily/sources/selected/approval"
    state = (await client.get(url)).json()
    consent = {"expected_definition_revision": 1, "expected_grant_revision": 0,
               "acknowledged": True, "audience_contract": state["audience_contract"]}
    assert (await client.put(url, json=consent)).status_code == 403
    session(client, configured, "bob")
    # Only the selected resource is read; no content enters responses or notices.
    root = config.workspace_root("bob")
    root.mkdir(parents=True)
    (root / "notes.md").write_text("PRIVATE FILE CANARY")
    with db.get_db(config.db_path) as conn:
        views, total = notifications.list_open(config, conn, "bob")
        assert total == 1 and "PRIVATE FILE CANARY" not in str(views)
    assert (await client.put(url, json={**consent, "acknowledged": False})).status_code == 422
    assert (await client.put(url, json={**consent, "expected_definition_revision": 0})).status_code == 409
    approved = await client.put(url, json=consent)
    assert approved.status_code == 200 and approved.json()["approved"], approved.text
    with db.get_db(config.db_path) as conn:
        assert notifications.list_open(config, conn, "bob")[1] == 0
    session(client, configured, "alice")
    assert (await client.put(ROOT + "/daily", json={**raw, "enabled": True, "revision": 1})).status_code == 200
    with db.get_db(config.db_path) as conn:
        definition = store.list_definitions(conn, "family")[0]
        run = store.enqueue_run(conn, config, definition["id"], actor_id="alice", request_id=str(uuid4()), now=NOW)
        claim = store.claim_run(conn, run_id=run["id"], now=NOW)
        store.publish_run(conn, config, run["id"], claim["attempt_token"], subject="Edition", body_md="Retained content", now=NOW)
    session(client, configured, "bob")
    assert (await client.request("DELETE", url, json={"expected_grant_revision": 0})).status_code == 409
    assert (await client.request("DELETE", url, json={"expected_grant_revision": 1})).status_code == 200
    assert (await client.get(ROOT + f"/daily/runs/{run['id']}" )).json()["body_md"] == "Retained content"
    session(client, configured, "alice")
    assert (await client.post(ROOT + "/daily/runs", json={"request_id": str(uuid4()), "mode": "preview"})).status_code == 409


async def test_all_users_admin_exception_and_module_independent_reading(client, configured):
    from istota.groups.system import ensure_all_users_group
    config = configured._config
    with db.get_db(config.db_path) as conn:
        group = ensure_all_users_group(conn, config)
    session(client, configured, "admin")
    url = BASE + f"/groups/{group['group_id']}/briefings"
    assert (await client.post(url, json={**payload(enabled=False, channel="in_app"), "revision": 0})).status_code == 200
    session(client, configured, "bob")
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE user_profiles SET disabled_modules=? WHERE user_id=?", ('["briefings"]', "bob"))
    response = await client.get(url)
    assert response.status_code == 200
    caps = response.json()["items"][0]["capabilities"]
    assert caps["read_briefings"] and not caps["author_briefings"] and not caps["receive_briefings"]
    assert (await client.post(url, json={**payload(enabled=False, channel="in_app"), "revision": 0})).status_code == 403


async def test_preview_body_is_hidden_after_definition_changes(client, configured):
    definition = await create(client)
    config = configured._config
    with db.get_db(config.db_path) as conn:
        run = store.enqueue_run(conn, config, definition["id"], actor_id="alice", request_id=str(uuid4()), mode="preview", now=NOW)
        claim = store.claim_run(conn, run_id=run["id"], now=NOW)
        store.publish_run(conn, config, run["id"], claim["attempt_token"], subject="Draft", body_md="UNPUBLISHED CANARY", now=NOW)
    url = ROOT + f"/daily/runs/{run['id']}"
    assert (await client.get(url)).json()["body_md"] == "UNPUBLISHED CANARY"
    assert (await client.put(ROOT + "/daily", json={**payload(enabled=False, channel="in_app"), "revision": 1})).status_code == 200
    assert (await client.get(url)).status_code == 404
    assert (await client.get(url + "/download")).status_code == 404


async def test_notification_write_failure_stays_pending_and_mutes_prevent_notices(client, configured, monkeypatch):
    from istota.briefings.group_delivery import queue_deliveries
    from istota.notifications import store as notifications
    _, run = await publish(client, configured)
    config = configured._config
    with db.get_db(config.db_path) as conn:
        store.set_delivery_preferences(conn, config, "family", actor_id="bob", outbound_muted=False, in_app_muted=True)
        with monkeypatch.context() as patch:
            patch.setattr(notifications, "write_notification", lambda *args, **kwargs: None)
            queue_deliveries(conn, config, now=NOW)
        rows = {r["user_id"]: r for r in store.list_recipients(conn, run["id"])}
        assert rows["alice"]["state"] == "pending" and rows["bob"]["state"] == "skipped"
        db.add_group_member(conn, "family", "carol", added_by="alice")
        conn.commit()
        queue_deliveries(conn, config, now=NOW)
        assert [r[0] for r in conn.execute("SELECT user_id FROM notifications WHERE source='group_briefing'")] == ["alice"]


async def test_editor_defaults_and_own_resources_only(client, configured, tmp_path, monkeypatch):
    from contextlib import nullcontext
    from istota.briefings.sources import contributions
    from istota.skills import calendar
    config = configured._config
    config.workspace_path = tmp_path / "workspace"
    config.briefings.shared_block_timezone = "Europe/Berlin"
    for user in ("alice", "bob"):
        root = config.workspace_root(user)
        root.mkdir(parents=True)
        (root / f"{user}.md").write_text("PRIVATE FILE CONTENT")
    monkeypatch.setattr(contributions, "_calendar_client", lambda config: nullcontext(object()))
    def owned(client, user):
        assert user == "alice"
        return [("My calendar", "https://calendar.example.com/alice/personal/")]
    monkeypatch.setattr(calendar, "owned_calendars", owned)
    targets = (await client.get(BASE + "/briefings/targets")).json()
    assert targets["timezone"] == "Europe/Berlin"
    assert targets["source_scopes"]["personal_file"] == "Personal contribution"
    assert targets["source_scopes"]["group_memory"] == "Current group"
    assert targets["source_scopes"]["shared_block"] == "Installation-shared"
    assert targets["source_scopes"]["email"] == "Installation-shared"
    assert targets["source_scopes"]["browse"] == "Public"
    url = BASE + "/groups/family/briefing-resources"
    response = await client.get(url + "?owner_id=bob")
    assert response.status_code == 200, response.text
    assert response.json()["files"] == ["alice.md"]
    assert response.json()["calendars"] == [{"value": "https://calendar.example.com/alice/personal/", "label": "My calendar"}]
    assert "PRIVATE FILE CONTENT" not in response.text and "bob.md" not in response.text
    session(client, configured, "admin")
    assert (await client.get(url)).status_code == 404
    client.cookies.clear()
    assert (await client.get(url)).status_code == 401


async def test_reader_schedule_summary_excludes_private_preview(client, configured):
    from datetime import datetime, timezone
    definition, run = await publish(client, configured)
    preview = await client.post(ROOT + "/daily/runs", json={"request_id": str(uuid4()), "mode": "preview"})
    assert preview.status_code == 200
    session(client, configured, "bob")
    item = (await client.get(ROOT)).json()["items"][0]
    assert datetime.fromisoformat(item["next_run"]) > datetime.now(timezone.utc)
    assert item["last_run"]["id"] == run["id"]
    assert item["last_run"]["state"] == "published"
    assert "body_md" not in str(item["last_run"])
    session(client, configured, "alice")
    assert (await client.put(ROOT + "/daily", json={**payload(enabled=False, channel="in_app"), "revision": 2})).status_code == 200
    assert (await client.get(ROOT)).json()["items"][0]["next_run"] is None


async def test_exclusion_owner_succession_and_revision(client, configured):
    definition = await create(client)
    raw = {**payload(enabled=False, channel="in_app", excluded_user_ids=["bob"]), "revision": 1}
    response = await client.put(ROOT + "/daily", json=raw)
    assert response.status_code == 200, response.text
    assert response.json()["excluded_user_ids"] == ["bob"]
    assert (await client.put(ROOT + "/daily", json=raw)).status_code == 409
    session(client, configured, "bob")
    assert "excluded_user_ids" not in (await client.get(ROOT + "/daily")).json()
    assert (await client.put(ROOT + "/daily", json={**raw, "revision": 2})).status_code == 403
    session(client, configured, "alice")
    assert (await client.put(BASE + "/groups/family/members/bob", json={"revision": 0, "role": "owner"})).status_code == 200
    assert (await client.put(BASE + "/groups/family/members/alice", json={"revision": 1, "role": "member"})).status_code == 200
    assert (await client.put(ROOT + "/daily", json={**raw, "revision": 2})).status_code == 403
    session(client, configured, "bob")
    current = (await client.get(ROOT + "/daily")).json()
    assert current["id"] == definition["id"] and current["excluded_user_ids"] == ["bob"]
    assert (await client.put(ROOT + "/daily", json={**raw, "revision": 2, "excluded_user_ids": []})).status_code == 200


async def test_excluded_delivery_retains_common_edition_read_and_download(client, configured, monkeypatch):
    from unittest.mock import Mock
    from types import SimpleNamespace
    from istota import scheduler
    from istota.brain import BrainResult
    from istota.briefings.group_delivery import queue_deliveries
    config = configured._config
    config.email.enabled = True
    config.email.bot_email = "bot@example.com"
    for user in ("alice", "bob"):
        from istota import user_profiles
        user_profiles.update_profile(config.db_path, user, email_addresses=[f"{user}@example.com"])
    brain = Mock(return_value=BrainResult(success=True, result_text="Common edition"))
    monkeypatch.setattr("istota.brain.make_brain", lambda config: SimpleNamespace(execute=brain, resolve_model_name=lambda role: "test-model"))
    monkeypatch.setattr("istota.brain.primary_brain_unavailable", lambda config: (True, None))
    monkeypatch.setattr("istota.brain.report_brain_result", lambda *a, **kw: None)
    sent = []
    monkeypatch.setattr("istota.skills.email._send_smtp", lambda msg, config, **kw: sent.append(msg))
    raw = payload(enabled=False, excluded_user_ids=["bob"])
    response = await client.post(ROOT, json={**raw, "revision": 0})
    assert response.status_code == 200, response.text
    assert (await client.put(ROOT + "/daily", json={**raw, "enabled": True, "revision": 1})).status_code == 200
    response = await client.post(ROOT + "/daily/runs", json={"request_id": str(uuid4()), "mode": "publish"})
    run_id = response.json()["id"]
    from istota.briefings.group_runs import advance_runs
    with db.get_db(config.db_path) as conn:
        tasks = advance_runs(conn, config)
    assert len(tasks) == 1
    assert scheduler.process_one_task(config, user_id="__briefings__") == (tasks[0], True)
    with db.get_db(config.db_path) as conn:
        tasks = queue_deliveries(conn, config)
    for task in tasks:
        assert scheduler.process_one_task(config, user_id="__briefings__") == (task, True)
    assert len(sent) == 1 and sent[0]["To"] == "alice@example.com"
    assert brain.call_count == 1
    with db.get_db(config.db_path) as conn:
        bob = [r for r in store.list_recipients(conn, run_id) if r["user_id"] == "bob"]
        assert {r["channel"] for r in bob} == {"email", "in_app"}
        assert all(r["state"] == "skipped" and r["error_code"] == "excluded" for r in bob)
        assert conn.execute("SELECT COUNT(*) FROM notifications WHERE source='group_briefing' AND user_id='bob'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM group_briefing_runs").fetchone()[0] == 1
    audience = (await client.get(ROOT + "/daily/audience")).json()
    assert (audience["deliverable"], audience["excluded"], audience["muted"], audience["missing_destination"]) == (1, 1, 0, 0)
    summary = (await client.get(ROOT + f"/daily/runs/{run_id}/delivery")).json()
    assert summary["reasons"] == {"excluded": 2, "muted": 0, "missing_destination": 0}
    session(client, configured, "bob")
    url = ROOT + f"/daily/runs/{run_id}"
    assert (await client.get(url)).json()["body_md"] == "Common edition"
    assert (await client.get(url + "/download")).text == "Common edition"


async def test_editable_definition_mutes_do_not_copy_inherited_group_mutes(client, configured):
    definition = await create(client)
    group_url = BASE + "/groups/family/briefing-delivery"
    local_url = ROOT + "/daily/delivery"
    assert (await client.put(group_url, json={"outbound_muted": True, "in_app_muted": False})).status_code == 200
    prefs = (await client.get(local_url)).json()
    assert prefs["outbound_muted"] is False
    saved = await client.put(local_url, json={"outbound_muted": prefs["outbound_muted"], "in_app_muted": True})
    assert saved.json()["outbound_muted"] is False
    assert (await client.put(group_url, json={"outbound_muted": False, "in_app_muted": False})).status_code == 200
    with db.get_db(configured._config.db_path) as conn:
        assert store.delivery_preferences(conn, "family", "alice", definition_id=definition["id"]) == {
            "outbound_muted": False, "in_app_muted": True}


async def test_group_editions_feed_lists_only_readable_published_editions(client, configured):
    definition, run = await publish(client, configured)
    preview = await client.post(ROOT + "/daily/runs", json={"request_id": str(uuid4()), "mode": "preview"})
    assert preview.status_code == 200
    feed = (await client.get(BASE + "/briefings/group-editions")).json()
    assert feed["total"] == 1
    assert feed["items"][0] == {"scope": "group", "run_id": run["id"], "group_id": "family",
                                "group_label": feed["items"][0]["group_label"], "briefing_name": "daily",
                                "briefing_title": definition["title"], "subject": "Edition",
                                "published_at": run["published_at"], "preview": "PRIVATE EDITION"}
    assert (await client.get(BASE + "/briefings/group-editions?group=other")).json() == {"items": [], "total": 0}
    session(client, configured, "admin")
    assert (await client.get(BASE + "/briefings/group-editions")).json() == {"items": [], "total": 0}



async def test_definition_reports_an_admin_hold_by_name_and_refuses_enabling(client, configured):
    definition = await create(client)
    assert (await client.get(ROOT + "/daily")).json()["held"] is None
    config = configured._config
    with db.get_db(config.db_path) as conn:
        store.set_hold(conn, config, definition["id"], admin_id="admin")
    owner = (await client.get(ROOT + "/daily")).json()
    assert owner["held"]["at"] and owner["held"]["by_label"] == "Admin"
    assert not {"admin_hold_at", "admin_hold_by"} & owner.keys()
    assert (await client.get(ROOT)).json()["items"][0]["held"]["by_label"] == "Admin"
    enable = await client.put(ROOT + "/daily", json={**payload(channel="in_app"), "revision": owner["revision"]})
    assert enable.status_code == 409 and enable.json()["error"] == "definition_held"
    saved = await client.put(ROOT + "/daily", json={**payload(enabled=False, channel="in_app", title="Renamed"),
                                                    "revision": owner["revision"]})
    assert saved.status_code == 200 and saved.json()["held"]["by_label"] == "Admin"
    session(client, configured, "bob")
    member = (await client.get(ROOT + "/daily")).json()
    assert member["held"]["by_label"] == "Admin" and "admin_hold_by" not in member
    with db.get_db(config.db_path) as conn:
        store.clear_hold(conn, config, definition["id"])
        store.set_hold(conn, config, definition["id"], admin_id="root@example.com")
    assert (await client.get(ROOT + "/daily")).json()["held"]["by_label"] == "an administrator"


async def test_a_deleted_definition_leaves_authoring_and_keeps_its_editions(client, configured):
    definition, run = await publish(client, configured)
    assert (await client.get(ROOT + "/daily")).json()["deleted"] is False
    with db.get_db(configured._config.db_path) as conn:
        store.delete_definition(conn, definition["id"], actor_id="admin")
    renamed = f"deleted-{definition['id']}-daily"
    assert (await client.get(ROOT)).json()["items"] == []
    assert (await client.get(ROOT + "/daily")).status_code == 404
    feed = (await client.get(BASE + "/briefings/group-editions")).json()
    assert [(item["briefing_name"], item["briefing_title"]) for item in feed["items"]] == [
        (renamed, definition["title"])]
    for user in ("bob", "alice"):
        session(client, configured, user)
        view = (await client.get(ROOT + "/" + renamed)).json()
        assert view["deleted"] is True and view["title"] == definition["title"]
        assert not {"deleted_at", "deleted_by"} & view.keys()
        edition = (await client.get(ROOT + f"/{renamed}/runs/{run['id']}")).json()
        assert edition["subject"] == "Edition" and edition["body_md"] == "PRIVATE EDITION"
        assert (await client.get(ROOT + f"/{renamed}/runs")).json()["total"] == 1
        assert (await client.get(ROOT + f"/{renamed}/runs/{run['id']}/delivery")).status_code == 200
        assert (await client.get(ROOT + f"/{renamed}/runs/{run['id']}/download")).status_code == 200
    for method, path, body in [
            ("PUT", "", {**payload(name=renamed, enabled=False, channel="in_app"), "revision": view["revision"]}),
            ("POST", "/runs", {"request_id": str(uuid4()), "mode": "preview"}),
            ("POST", f"/runs/{run['id']}/retry", {}),
            ("PUT", "/delivery", {"outbound_muted": True, "in_app_muted": True}),
            ("GET", "/audience", None)]:
        response = await client.request(method, ROOT + "/" + renamed + path, json=body)
        assert response.status_code == 404, (method, path, response.text)
    recreated = await create(client)
    assert recreated["name"] == "daily" and recreated["id"] != definition["id"]


async def test_an_owner_deletes_a_disabled_draft(client, configured):
    draft = await create(client)
    stale = await client.request("DELETE", ROOT + "/daily", json={"revision": draft["revision"] + 1})
    assert stale.status_code == 409 and stale.json()["error"] == "revision_conflict"
    assert (await client.request("DELETE", ROOT + "/daily", json={"revision": draft["revision"]},
                                 headers={"origin": "https://other.example.com"})).status_code == 403
    session(client, configured, "bob")
    member = await client.request("DELETE", ROOT + "/daily", json={"revision": draft["revision"]})
    assert member.status_code == 403
    session(client, configured, "alice")
    deleted = await client.request("DELETE", ROOT + "/daily", json={"revision": draft["revision"]})
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"ok": True, "deleted": True, "id": draft["id"]}
    assert (await client.get(ROOT)).json()["items"] == []
    assert (await client.get(ROOT + "/daily")).status_code == 404
    with db.get_db(configured._config.db_path) as conn:
        row = store.get_definition(conn, draft["id"])
    assert row["deleted_by"] == "alice" and row["name"] == f"deleted-{draft['id']}-daily"
    assert (await create(client))["id"] != draft["id"]


async def test_an_owner_cannot_delete_an_enabled_briefing(client, configured):
    definition, _ = await publish(client, configured)
    current = (await client.get(ROOT + "/daily")).json()
    refused = await client.request("DELETE", ROOT + "/daily", json={"revision": current["revision"]})
    assert refused.status_code == 409 and refused.json()["error"] == "disable_first"
    assert (await client.get(ROOT + "/daily")).json()["id"] == definition["id"]
    off = await client.put(ROOT + "/daily", json={**payload(enabled=False, channel="in_app"),
                                                  "revision": current["revision"]})
    assert off.status_code == 200
    again = await client.request("DELETE", ROOT + "/daily", json={"revision": off.json()["revision"]})
    assert again.status_code == 200
