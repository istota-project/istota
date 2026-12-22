"""File definitions reconcile through workspace writes and the scheduler loader."""

import pytest

from istota import cron_loader, db, user_profiles
from istota.config import load_config
from istota.lib import toml_write
from istota.settings_plan import engine
from istota.settings_plan.schema import parse_plan
from istota.storage import resolve_user_config_dir


@pytest.fixture
def install(tmp_path, monkeypatch):
    admins = tmp_path / "admins"
    admins.write_text("alice\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(admins))
    database = tmp_path / "framework.db"
    db.init_db(database)
    config_path = tmp_path / "config.toml"
    config_path.write_text(toml_write.dumps({
        "db_path": str(database), "workspace_path": str(tmp_path / "workspace"),
        "temp_dir": str(tmp_path / "temp"),
    }))
    user_profiles.provision_user(database, "alice", {})
    config = load_config(config_path, apply_db_overlays=False)
    cron = resolve_user_config_dir(config, "alice") / "CRON.md"
    cron.parent.mkdir(parents=True)
    return config_path, config, cron


def preview(install, jobs, **options):
    context = engine.Context(install[0])
    plan = parse_plan({"users": {"alice": {"scheduled_jobs": jobs}}})
    operations = engine.build_plan(plan, context, engine.Options(**options))
    return context, operations


def seed(install):
    install[2].write_text('Before\n```toml\nlabel = "keep"\n'
                          '[[jobs]]\nname = "daily"\ncron = "0 9 * * *"\nprompt = "Review"\n'
                          '[[jobs]]\nname = "other"\ncron = "0 8 * * *"\nprompt = "Other"\n'
                          '```\nAfter\n')


def scheduled_jobs(install):
    with db.get_db(install[1].db_path) as conn:
        return [tuple(row) for row in conn.execute("SELECT * FROM scheduled_jobs ORDER BY id")]


def test_merge_keeps_prose_and_unrelated_toml_without_syncing(install):
    seed(install)
    with db.get_db(install[1].db_path) as conn:
        cron_loader.sync_cron_jobs_to_db(conn, "alice", cron_loader.load_cron_jobs(install[1], "alice"))
    before = scheduled_jobs(install)
    assert len(before) == 2
    context, operations = preview(install, [{"name": "daily", "target": "email"}])
    assert [(op.identity, op.action) for op in operations] == [("daily", "update")]
    result = engine.execute_plan(operations, context)
    assert result.exit_code == 2 and not result.restart_required
    assert scheduled_jobs(install) == before
    content = install[2].read_text()
    assert content.startswith('Before\n```toml\n') and content.endswith('```\nAfter\n')
    doc = cron_loader.parse_cron_document(content, context.config, "alice")
    import tomllib
    assert tomllib.loads(doc.block)["label"] == "keep"
    assert [(job.name, job.prompt, job.target) for job in doc.jobs] == [
        ("daily", "Review", "email"), ("other", "Other", "")]
    context, operations = preview(install, [{"name": "daily", "target": "email"}])
    assert engine.execute_plan(operations, context).exit_code == 0
    assert install[2].read_text() == content


def test_real_sync_preserves_suspension_and_module_jobs(install):
    seed(install)
    config = install[1]
    with db.get_db(config.db_path) as conn:
        cron_loader.sync_cron_jobs_to_db(conn, "alice", cron_loader.load_cron_jobs(config, "alice"))
        conn.execute("UPDATE scheduled_jobs SET auto_disabled_at = '2026-01-01', consecutive_failures = 5 WHERE name = 'daily'")
        conn.execute("INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt) VALUES (?, ?, ?, ?)",
                     ("alice", "_module.example", "0 8 * * *", "Module"))
    for declaration, suspended in [({"target": "email"}, True), ({"prompt": "Fixed"}, False)]:
        context, operations = preview(install, [{"name": "daily", **declaration}], prune=True)
        assert engine.execute_plan(operations, context).exit_code == 2
        with db.get_db(config.db_path) as conn:
            cron_loader.sync_cron_jobs_to_db(conn, "alice", cron_loader.load_cron_jobs(config, "alice"))
            jobs = {job.name: job for job in db.get_user_scheduled_jobs(conn, "alice")}
        assert set(jobs) == {"daily", "_module.example"}
        assert bool(jobs["daily"].auto_disabled_at) is suspended
        assert jobs["daily"].consecutive_failures == (5 if suspended else 0)


@pytest.mark.parametrize("template", [None, "Notes\n", "Notes\n```toml\n# Example\n```\n"])
def test_empty_missing_or_template_is_noop_even_with_prune(install, template):
    if template is not None:
        install[2].write_text(template)
    context, operations = preview(install, [], prune=True)
    assert engine.execute_plan(operations, context).exit_code == 0
    assert install[2].exists() is (template is not None)
    if template is not None:
        assert install[2].read_text() == template


def test_empty_prune_writes_explicit_empty_array_and_sync_deletes_only_file_jobs(install):
    seed(install)
    with db.get_db(install[1].db_path) as conn:
        cron_loader.sync_cron_jobs_to_db(conn, "alice", cron_loader.load_cron_jobs(install[1], "alice"))
    original = install[2].read_bytes()
    context, operations = preview(install, [])
    assert engine.execute_plan(operations, context).exit_code == 0
    assert install[2].read_bytes() == original
    context, operations = preview(install, [], prune=True)
    assert engine.execute_plan(operations, context).exit_code == 2
    assert "jobs = []" in install[2].read_text()
    doc = cron_loader.load_cron_document(install[1], "alice")
    assert not doc.is_template and doc.states_no_jobs
    with db.get_db(install[1].db_path) as conn:
        cron_loader.sync_cron_jobs_to_db(conn, "alice", doc.jobs)
        assert db.get_user_scheduled_jobs(conn, "alice") == []


def test_stale_revision_refuses_write(install):
    seed(install)
    context, operations = preview(install, [{"name": "daily", "prompt": "Planned"}])
    install[2].write_text(install[2].read_text() + "Concurrent notes\n")
    current = install[2].read_bytes()
    result = engine.execute_plan(operations, context)
    assert result.errors == [{"code": "state_changed", "path": ["users", "alice", "scheduled_jobs"]}]
    assert install[2].read_bytes() == current


@pytest.mark.parametrize("block", [
    '[[jobs]]\nname = "daily"\ncron = "0 9 * * *"\nprompt = "Review"\nunknown = "private-placeholder"\n',
    '[[jobs]]\nname = "daily"\ncron = "0 9 * * *"\n',
    '[[jobs]]\nname = "daily"\ncron = "0 9 * * *"\nprompt = "Review"\nenabled = "false"\n',
    '[[jobs]]\nname = "daily"\ncron = "0 9 * * *"\nprompt = "Review"\n' * 2,
    'jobs = [1]\n', 'broken = [\n',
])
def test_uninterpretable_current_definitions_are_never_erased(install, block):
    install[2].write_text("```toml\n" + block + "```\n")
    before = install[2].read_bytes()
    with pytest.raises(engine.ExecutionError, match="cron_file_invalid") as error:
        preview(install, [], prune=True)
    assert "private-placeholder" not in str(error.value)
    assert install[2].read_bytes() == before


@pytest.mark.parametrize("fields", [
    {"cron": "invalid"}, {"target": "unknown"}, {"target": "group:private,email"},
    {"room": "private-bob"}, {"target": "web:private-bob"}, {"brain": "native"},
    {"publish_shared_kv": "namespace/"}, {"command": "echo hello"},
])
def test_invalid_desired_job_refuses_entire_plan(install, fields):
    with db.get_db(install[1].db_path) as conn:
        db.register_room(conn, "private-bob", "bob", origin="web")
    context = engine.Context(install[0])
    plan = parse_plan({"users": {"alice": {"profile": {"display_name": "Changed"},
                       "scheduled_jobs": [{"name": "daily", "cron": "0 9 * * *", "prompt": "Review", **fields}]}}})
    with pytest.raises(engine.ExecutionError):
        engine.build_plan(plan, context, engine.Options())
    assert not install[2].exists()
    assert user_profiles.get_profile(install[1].db_path, "alice").display_name == "alice"


def test_a_job_timezone_lands_in_cron_md(install):
    seed(install)
    context, operations = preview(install, [{"name": "daily", "timezone": "America/New_York"}])
    assert [(op.identity, op.action) for op in operations] == [("daily", "update")]
    assert operations[0].changes == [{"path": ["timezone"], "before": "", "after": "America/New_York"}]
    assert engine.execute_plan(operations, context).exit_code == 2
    content = install[2].read_text()
    assert 'cron = "0 9 * * *"\ntimezone = "America/New_York"\n' in content
    doc = cron_loader.parse_cron_document(content, context.config, "alice")
    assert {job.name: job.timezone for job in doc.jobs} == {"daily": "America/New_York", "other": ""}


def test_an_unknown_job_timezone_refuses_the_plan(install):
    seed(install)
    before = install[2].read_bytes()
    with pytest.raises(engine.ExecutionError, match="cron_file_invalid"):
        preview(install, [{"name": "daily", "timezone": "America/NewYork"}])
    assert install[2].read_bytes() == before


@pytest.mark.parametrize("fields", [
    {"command": "echo hello"}, {"prompt": "Review", "brain": "native"},
    {"prompt": "Review", "publish_shared_kv": "daily"}, {"prompt": "Review", "provider": "openrouter"},
])
def test_user_authority_is_not_the_operator_authority(install, fields, monkeypatch, tmp_path):
    admins = tmp_path / "other-admins"
    admins.write_text("bob\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(admins))
    with pytest.raises(engine.ExecutionError):
        preview(install, [{"name": "daily", "cron": "0 9 * * *", **fields}])
    assert not install[2].exists()


def test_empty_admins_file_counts_the_stored_users(install, monkeypatch, tmp_path):
    # The plan loads config with no DB overlay, so the stored users are what
    # make an empty admins file mean "nobody" here as it does in the daemon (#745).
    empty = tmp_path / "empty-admins"
    empty.write_text("")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(empty))
    job = [{"name": "daily", "cron": "0 9 * * *", "command": "echo hello"}]
    preview(install, job)
    user_profiles.provision_user(install[1].db_path, "bob", {})
    with pytest.raises(engine.ExecutionError):
        preview(install, job)
    assert not install[2].exists()


def test_prompt_file_snapshot_keeps_reference_and_explicit_defaults(install):
    from istota.settings_plan.files import snapshot_cron
    from istota.settings_plan.schema import JOB_FIELDS
    from istota.workspace import text_files

    prompt = install[2].parent / "review.txt"
    prompt.write_text("Private prompt content")
    reference = "/Users/alice/istota/config/review.txt"
    context, operations = preview(install, [{"name": "daily", "cron": "0 9 * * *", "prompt_file": reference}])
    assert engine.execute_plan(operations, context).exit_code == 2
    with db.get_db(install[1].db_path) as conn:
        definitions, revision = snapshot_cron(conn, context.config, "alice")
    assert set(definitions[0]) == set(JOB_FIELDS)
    assert definitions[0]["prompt_file"] == reference and definitions[0]["prompt"] == ""
    assert "Private prompt content" not in repr(definitions)
    assert revision == text_files.revision(install[2].read_text())
    context, operations = preview(install, definitions)
    assert engine.execute_plan(operations, context).exit_code == 0


def test_snapshot_refuses_pending_migration_but_ignores_module_rows(install):
    from istota.settings_plan.files import snapshot_cron

    with db.get_db(install[1].db_path) as conn:
        conn.execute("INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt) VALUES (?, ?, ?, ?)",
                     ("alice", "_module.example", "0 8 * * *", "Module"))
        assert snapshot_cron(conn, install[1], "alice")[0] == []
        conn.execute("INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt) VALUES (?, ?, ?, ?)",
                     ("alice", "legacy", "0 8 * * *", "Legacy"))
        with pytest.raises(engine.ExecutionError, match="cron_file_migration_required"):
            snapshot_cron(conn, install[1], "alice")
    with pytest.raises(engine.ExecutionError, match="cron_file_migration_required"):
        preview(install, [], prune=True)
    assert not install[2].exists()


def test_cli_dry_run_and_create_preserve_template_prose(install, tmp_path, monkeypatch, capsys):
    from istota import cli
    import json

    template = "Keep these notes.\n"
    install[2].write_text(template)
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"users": {"alice": {"scheduled_jobs": [
        {"name": "daily", "cron": "0 9 * * *", "command": "istota-skill todos list", "target": "none"},
    ]}}}))
    for flags, expected in [(["--dry-run"], 2), ([], 2), ([], 0)]:
        monkeypatch.setattr("sys.argv", ["istota", "-c", str(install[0]), "apply", "-f", str(plan), "--format", "json", *flags])
        code = 0
        try:
            cli.main()
        except SystemExit as result:
            code = result.code
        assert code == expected
        report = json.loads(capsys.readouterr().out)
        assert report["restart_required"] is False
        if flags:
            assert install[2].read_text() == template
    assert install[2].read_text().startswith(template)


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_non_regular_files_refused(install, tmp_path, kind):
    import os

    if kind == "symlink":
        other = tmp_path / "other.md"
        other.write_text("Keep")
        install[2].symlink_to(other)
    else:
        os.mkfifo(install[2])
    with pytest.raises(engine.ExecutionError, match="file_unavailable"):
        preview(install, [])


def test_revoked_room_is_rechecked_before_write(install):
    with db.get_db(install[1].db_path) as conn:
        db.register_room(conn, "private-alice", "alice", origin="web")
    context, operations = preview(install, [{"name": "daily", "cron": "0 9 * * *", "prompt": "Review",
                                           "room": "private-alice", "target": "web:private-alice"}])
    # Archived after the preview. Becoming shared is no longer a revocation for
    # the job's own room: the runtime runs it there with scopes withheld.
    with db.get_db(install[1].db_path) as conn:
        db.set_room_archived(conn, "private-alice", True)
    result = engine.execute_plan(operations, context)
    assert result.errors == [{"code": "state_changed", "path": ["users", "alice", "scheduled_jobs"]}]
    assert not install[2].exists()


def test_file_lock_timeout_is_named_and_writes_nothing(install, monkeypatch):
    from functools import partial
    from istota.workspace import text_files

    context, operations = preview(install, [{"name": "daily", "cron": "0 9 * * *", "prompt": "Review"}])
    lock = text_files.file_lock
    with lock(context.config, "alice", install[2]):
        monkeypatch.setattr(text_files, "file_lock", partial(lock, timeout_seconds=0.01))
        result = engine.execute_plan(operations, context)
    assert result.errors == [{"code": "lock_timeout", "path": ["users", "alice", "scheduled_jobs"]}]
    assert not install[2].exists()


def test_nonadmin_skill_command_and_new_user_directory(install, monkeypatch, tmp_path):
    admins = tmp_path / "other-admins"
    admins.write_text("bob\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(admins))
    install[2].parent.rmdir()
    context, operations = preview(install, [{"name": "daily", "cron": "0 9 * * *", "command": "istota-skill todos list"}])
    assert not install[2].parent.exists()
    assert engine.execute_plan(operations, context).exit_code == 2
    assert cron_loader.load_cron_jobs(context.config, "alice")[0].command == "istota-skill todos list"


def test_failed_atomic_writer_reports_no_applied_operation(install, monkeypatch):
    from istota import storage

    seed(install)
    before = install[2].read_bytes()
    context, operations = preview(install, [{"name": "daily", "prompt": "Updated"}])
    monkeypatch.setattr(storage, "write_regular_file", lambda path, content, **_: False)
    result = engine.execute_plan(operations, context)
    assert result.exit_code == 1 and not result.changed
    assert result.errors == [{"code": "file_write_failed", "path": ["users", "alice", "scheduled_jobs"]}]
    assert install[2].read_bytes() == before


# Heartbeat definitions share the same file unit as scheduled jobs.
def heartbeat_preview(install, declaration, **options):
    context = engine.Context(install[0])
    plan = parse_plan({"users": {"alice": {"heartbeat": declaration}}})
    return context, engine.build_plan(plan, context, engine.Options(**options))


def heartbeat_seed(install):
    path = install[2].with_name("HEARTBEAT.md")
    path.write_text('Before\n```toml\nlabel = "keep"\n'
                    '[settings]\nquiet_hours = ["22:00-07:00"]\ndefault_cooldown_minutes = 90\n'
                    '[[checks]]\nname = "inbox"\ntype = "file-watch"\npath = "/Users/alice/inbox"\n'
                    'cooldown_minutes = 15\ninterval_minutes = 10\n'
                    '[[checks]]\nname = "other"\ntype = "self-check"\n```\nAfter\n')
    return path


def test_heartbeat_merge_real_loader_and_runtime_preserved(install):
    from istota import heartbeat
    import tomllib

    path = heartbeat_seed(install)
    with db.get_db(install[1].db_path) as conn:
        conn.execute("INSERT INTO heartbeat_state (user_id, check_name, consecutive_errors) VALUES (?, ?, ?)",
                     ("alice", "inbox", 4))
    before_db = install[1].db_path.read_bytes()
    context, operations = heartbeat_preview(install, {
        "settings": {"quiet_hours": []},
        "checks": [{"name": "inbox", "channel": "email", "reset": ["cooldown_minutes"]}],
    })
    result = engine.execute_plan(operations, context)
    assert result.exit_code == 2 and not result.restart_required
    assert install[1].db_path.read_bytes() == before_db
    content = path.read_text()
    assert content.startswith('Before\n```toml\n') and content.endswith('```\nAfter\n')
    assert 'reset' not in content
    assert tomllib.loads(content.split('```toml\n')[1].split('```')[0])["label"] == "keep"
    settings, checks = heartbeat.load_heartbeat_config(context.config, "alice")
    assert settings.quiet_hours == [] and settings.default_cooldown_minutes == 90
    assert [(c.name, c.channel, c.cooldown_minutes, c.interval_minutes) for c in checks] == [
        ("inbox", "email", None, 10), ("other", "", None, None)]
    context, operations = heartbeat_preview(install, {"checks": [{"name": "inbox", "channel": "email"}]})
    assert engine.execute_plan(operations, context).exit_code == 0
    assert path.read_text() == content


@pytest.mark.parametrize("declaration,prune,names", [
    ({"settings": {}}, True, ["inbox", "other"]),
    ({"checks": []}, False, ["inbox", "other"]),
    ({"checks": []}, True, []),
])
def test_heartbeat_presence_and_empty_collections(install, declaration, prune, names):
    from istota.settings_plan.files import snapshot_heartbeat

    path = heartbeat_seed(install)
    context, operations = heartbeat_preview(install, declaration, prune=prune)
    assert engine.execute_plan(operations, context).exit_code == (2 if not names else 0)
    definitions, _ = snapshot_heartbeat(context.config, "alice")
    assert [c["name"] for c in definitions["checks"]] == names
    assert definitions["settings"]["default_cooldown_minutes"] == 90
    if not names:
        assert 'checks = []' in path.read_text()


def test_heartbeat_snapshot_clears_inherited_overrides_and_is_idempotent(install):
    from istota.settings_plan.files import snapshot_heartbeat
    from istota import heartbeat
    from istota.workspace import text_files

    path = heartbeat_seed(install)
    source = path.read_text().replace('cooldown_minutes = 15\ninterval_minutes = 10\n', '')
    path.write_text(source)
    definitions, revision = snapshot_heartbeat(install[1], "alice")
    assert revision == text_files.revision(source)
    assert definitions["checks"][0]["reset"] == ["cooldown_minutes", "interval_minutes", "max_age_hours"]
    assert definitions["checks"][0]["channel"] == ""
    context, operations = heartbeat_preview(install, definitions)
    assert engine.execute_plan(operations, context).exit_code == 0
    heartbeat_seed(install)
    context, operations = heartbeat_preview(install, definitions)
    assert engine.execute_plan(operations, context).exit_code == 2
    _, checks = heartbeat.load_heartbeat_config(context.config, "alice")
    assert checks[0].cooldown_minutes is None and checks[0].interval_minutes is None


@pytest.mark.parametrize("template", [None, "Notes\n", "Notes\n```toml\n# Example\n```\n"])
def test_heartbeat_empty_template_and_settings_only(install, template):
    from istota.settings_plan.files import snapshot_heartbeat

    path = install[2].with_name("HEARTBEAT.md")
    if template is not None:
        path.write_text(template)
    context, operations = heartbeat_preview(install, {"settings": {}, "checks": []}, prune=True)
    assert engine.execute_plan(operations, context).exit_code == 0
    assert path.exists() is (template is not None)
    context, operations = heartbeat_preview(install, {"settings": {"default_cooldown_minutes": 120}})
    assert engine.execute_plan(operations, context).exit_code == 2
    assert snapshot_heartbeat(context.config, "alice")[0]["settings"]["default_cooldown_minutes"] == 120
    if template:
        assert path.read_text().startswith("Notes\n")


def test_heartbeat_stale_revision_and_runtime_change(install):
    path = heartbeat_seed(install)
    context, operations = heartbeat_preview(install, {"checks": [{"name": "inbox", "channel": "email"}]})
    path.write_text(path.read_text() + "Concurrent notes\n")
    before = path.read_bytes()
    result = engine.execute_plan(operations, context)
    assert result.errors == [{"code": "state_changed", "path": ["users", "alice", "heartbeat"]}]
    assert path.read_bytes() == before
    context, operations = heartbeat_preview(install, {"checks": []}, prune=True)
    with db.get_db(install[1].db_path) as conn:
        conn.execute("INSERT INTO heartbeat_state (user_id, check_name, consecutive_errors) VALUES (?, ?, ?)",
                     ("alice", "inbox", 5))
    assert engine.execute_plan(operations, context).exit_code == 2
    with db.get_db(install[1].db_path) as conn:
        assert conn.execute("SELECT consecutive_errors FROM heartbeat_state").fetchone()[0] == 5


@pytest.mark.parametrize("block", [
    '[[checks]]\nname = "bad"\n',
    '[[checks]]\nname = "bad"\ntype = "unknown"\n',
    '[[checks]]\nname = "bad"\ntype = "self-check"\nunknown = "private-placeholder"\n',
    '[[checks]]\nname = "bad"\ntype = "self-check"\n' * 2,
    'checks = [1]\n', 'broken = [\n',
    '[settings]\nunknown = "private-placeholder"\n',
])
def test_heartbeat_invalid_current_file_is_not_erased(install, block, caplog):
    path = install[2].with_name("HEARTBEAT.md")
    path.write_text("```toml\n" + block + "```\n")
    before = path.read_bytes()
    with pytest.raises(engine.ExecutionError, match="heartbeat_file_invalid") as error:
        heartbeat_preview(install, {"checks": []}, prune=True)
    assert path.read_bytes() == before
    assert "private-placeholder" not in str(error.value) + caplog.text


@pytest.mark.parametrize("block, where", [
    ('[[checks]]\nname = "a"\ntype = "self-check"\n[[checks]]\nname = "b"\ntype = "url-health"\n'
     'url = "https://example.com"\ndescription = "private-placeholder"\n', ["checks", 1, "description"]),
    ('[[checks]]\nname = "a"\ntype = "url-health"\nurl = "https://example.com"\ntimeout = "private-placeholder"\n',
     ["checks", 0, "timeout"]),
    ('[[checks]]\nname = "a"\ntype = "self-check"\nreset = ["interval_minutes"]\n', ["checks", 0, "reset"]),
    ('broken = [\n', ["invalid_toml"]),
])
def test_a_snapshot_refusal_says_where_in_heartbeat_md_and_not_what(install, block, where):
    from istota.settings_plan.files import snapshot_heartbeat

    install[2].with_name("HEARTBEAT.md").write_text("```toml\n" + block + "```\n")
    with pytest.raises(engine.ExecutionError, match="heartbeat_file_invalid") as error:
        snapshot_heartbeat(install[1], "alice")
    assert error.value.path == ["users", "alice", "heartbeat", *where]
    assert "private-placeholder" not in repr(error.value.path)


def test_heartbeat_new_checks_validate_without_running(install, monkeypatch):
    from istota import heartbeat

    def unexpected(*args, **kwargs):
        pytest.fail("preview must not execute checks")
    monkeypatch.setattr(heartbeat, "run_check", unexpected)
    monkeypatch.setattr(heartbeat.httpx, "get", unexpected)
    context, operations = heartbeat_preview(install, {"checks": [
        {"name": "web", "type": "url-health", "url": "https://example.com"},
        {"name": "shell", "type": "shell-command", "command": "echo ok"},
    ]})
    assert not install[2].with_name("HEARTBEAT.md").exists()
    assert engine.execute_plan(operations, context).exit_code == 2


@pytest.mark.parametrize("check", [
    {"name": "bad"}, {"name": "bad", "type": "file-watch"},
    {"name": "bad", "type": "self-check", "interval_minutes": -1},
])
def test_heartbeat_invalid_merged_definition_refuses_plan(install, check):
    with pytest.raises(engine.ExecutionError):
        heartbeat_preview(install, {"checks": [check]})
    assert not install[2].with_name("HEARTBEAT.md").exists()


@pytest.mark.parametrize("check", [
    {"name": "inbox", "max_age_hours": 2, "reset": ["max_age_hours"]},
    {"name": "other", "reset": ["max_age_hours"]},
])
def test_heartbeat_age_reset_rejects_conflict_and_wrong_merged_type(install, check):
    from istota.settings_plan.schema import SchemaError

    path = heartbeat_seed(install)
    before = path.read_bytes()
    with pytest.raises((engine.ExecutionError, SchemaError)):
        heartbeat_preview(install, {"checks": [check]})
    assert path.read_bytes() == before


def test_heartbeat_age_reset_clears_destination_limit(install):
    from istota import heartbeat
    from istota.settings_plan.files import snapshot_heartbeat

    path = heartbeat_seed(install)
    snapshot, _ = snapshot_heartbeat(install[1], "alice")
    path.write_text(path.read_text().replace('cooldown_minutes = 15', 'max_age_hours = 1\ncooldown_minutes = 15'))
    context, operations = heartbeat_preview(install, snapshot)
    assert engine.execute_plan(operations, context).exit_code == 2
    assert "max_age_hours" not in path.read_text()
    assert "max_age_hours" not in heartbeat.load_heartbeat_config(context.config, "alice")[1][0].config
    context, operations = heartbeat_preview(install, snapshot)
    assert engine.execute_plan(operations, context).exit_code == 0


@pytest.mark.parametrize("content", ['```toml\n[[checks]]\n', '```TOML\n[[checks]]\n```\n'])
def test_heartbeat_malformed_fence_is_refused(install, content):
    path = install[2].with_name("HEARTBEAT.md")
    path.write_text(content)
    with pytest.raises(engine.ExecutionError, match="heartbeat_file_invalid"):
        heartbeat_preview(install, {"checks": []}, prune=True)
    assert path.read_text() == content


@pytest.mark.parametrize("check", [
    {"name": "web", "type": "url-health", "url": "https://example.com"},
    {"name": "shell", "type": "shell-command", "command": "echo ok"},
    {"name": "watch", "type": "file-watch", "path": "/Users/bob/private"},
    {"name": "due", "type": "task-deadline", "path": "/Users/bob/todo.md"},
])
def test_heartbeat_rejects_other_users_paths_and_admin_checks(install, check, monkeypatch, tmp_path):
    admins = tmp_path / "other-admins"
    admins.write_text("bob\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(admins))
    with pytest.raises(engine.ExecutionError, match="validation_error"):
        heartbeat_preview(install, {"checks": [check]})
    assert not install[2].with_name("HEARTBEAT.md").exists()


def test_heartbeat_warns_once_about_a_task_deadline_with_no_path(install):
    # #1176: the check no longer reads TASKS.md, so without a path it is
    # inactive; apply says so rather than refusing the plan.
    context, operations = heartbeat_preview(install, {"checks": [
        {"name": "due", "type": "task-deadline"},
        {"name": "due2", "type": "task-deadline"},
        {"name": "named", "type": "task-deadline", "path": "/Users/alice/todo.md"},
    ]})
    assert engine.execute_plan(operations, context).exit_code in (0, 2)
    inactive = [w for w in context.warnings if "no path is inactive" in w]
    assert inactive == ["users.alice.heartbeat: a task-deadline check with no path"
                        " is inactive; give it a path in the user's folder"]


def test_heartbeat_defaults_match_handler_configuration(install):
    from istota.settings_plan.files import snapshot_heartbeat

    context, operations = heartbeat_preview(install, {"checks": [
        {"name": "self", "type": "self-check"},
        {"name": "web", "type": "url-health", "url": "https://example.com"},
        {"name": "shell", "type": "shell-command", "command": "echo ok"},
    ]})
    assert engine.execute_plan(operations, context).exit_code == 2
    definitions, _ = snapshot_heartbeat(context.config, "alice")
    checks = {check["name"]: check for check in definitions["checks"]}
    assert checks["self"]["execution_test"] is True
    assert checks["web"]["expected_status"] == 200 and checks["web"]["timeout"] == 10
    assert checks["shell"]["timeout"] == 30 and checks["shell"]["condition"] == ""
    assert checks["shell"]["message"] == "Check failed: {value}"


def test_cron_revoked_admin_is_rechecked_before_write(install, tmp_path):
    context, operations = preview(install, [
        {"name": "shell", "cron": "0 9 * * *", "command": "echo ok"},
    ])
    (tmp_path / "admins").write_text("bob\n")
    result = engine.execute_plan(operations, context)
    assert result.errors == [{"code": "state_changed", "path": ["users", "alice", "scheduled_jobs"]}]
    assert not install[2].exists()


def test_heartbeat_revoked_admin_is_rechecked_before_write(install, tmp_path, monkeypatch):
    context, operations = heartbeat_preview(install, {"checks": [
        {"name": "web", "type": "url-health", "url": "https://example.com"},
    ]})
    admins = tmp_path / "other-admins"
    admins.write_text("bob\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(admins))
    result = engine.execute_plan(operations, context)
    assert result.errors == [{"code": "state_changed", "path": ["users", "alice", "heartbeat"]}]
    assert not install[2].with_name("HEARTBEAT.md").exists()


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_heartbeat_nonregular_file_refused(install, tmp_path, kind):
    import os

    path = install[2].with_name("HEARTBEAT.md")
    if kind == "symlink":
        target = tmp_path / "target.md"
        target.write_text("Notes")
        path.symlink_to(target)
    else:
        os.mkfifo(path)
    with pytest.raises(engine.ExecutionError, match="file_unavailable"):
        heartbeat_preview(install, {"checks": []}, prune=True)


def test_heartbeat_cli_dry_run_write_and_repeat(install, tmp_path, monkeypatch, capsys):
    from istota import cli
    import json

    path = heartbeat_seed(install)
    before = path.read_bytes()
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"users": {"alice": {"heartbeat": {"checks": [
        {"name": "inbox", "reset": ["cooldown_minutes", "interval_minutes", "max_age_hours"]},
    ]}}}}))
    for flags, expected in [(["--dry-run"], 2), ([], 2), ([], 0)]:
        monkeypatch.setattr("sys.argv", ["istota", "-c", str(install[0]), "apply", "-f", str(plan), "--format", "json", *flags])
        code = 0
        try:
            cli.main()
        except SystemExit as result:
            code = result.code
        assert code == expected
        report = json.loads(capsys.readouterr().out)
        assert report["restart_required"] is False
        if flags:
            assert path.read_bytes() == before


def test_the_shipped_heartbeat_examples_pass_the_snapshot_validator():
    """The example file and the skill's example teach the form users copy; a
    field the daemon does not read made a copied file unexportable."""
    import re
    from pathlib import Path

    from istota import storage
    from istota.settings_plan.files import _heartbeat_document

    _heartbeat_document(storage.HEARTBEAT_EXAMPLE, "alice")
    skill = (Path(storage.__file__).parent / "skills" / "heartbeat" / "skill.md").read_text()
    blocks = [match.group(0) for match in re.finditer(r"```toml\n.*?```", skill, re.S)]
    assert blocks
    for block in blocks:
        _heartbeat_document(block + "\n", "alice")
