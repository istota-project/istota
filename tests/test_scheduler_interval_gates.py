"""The scheduler's periodic checks, as one table (F33).

``run_daemon`` used to state each check three times: a ``last_*`` clock seeded
about 130 lines above the loop, an ``if now - clock >= interval`` block inside
it, and — for nine of them — a re-inlined copy of the same body in
``run_scheduler``. ``build_interval_gates`` is now the one statement.

The consolidation claims no behaviour change, and two properties carry that
claim. **Every field binding is preserved**, including the four gates that read
``briefing_check_interval`` for something that is not a briefing; renaming those
config keys is an operator-visible change across four files and is deliberately
out of scope. **Every ordering is preserved**, which matters because some gates
depend on it — shared files are organized before TASKS.md is polled so the
poller finds them in place.

``EXPECTED_BINDINGS`` below was extracted mechanically from ``run_daemon``
*before* the change (``ea049668``), by matching every ``now - last_x >=`` gate
condition in source order. It is the baseline, not a restatement of the new
table: a binding silently altered while the table was written fails here.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from dataclasses import replace

import pytest

from istota import scheduler as sched
from istota.config import (
    Config,
    DeveloperConfig,
    MemorySearchConfig,
    NextcloudConfig,
    SchedulerConfig,
    SecurityConfig,
    UserConfig,
    WebConfig,
    load_config,
)
from istota.scheduler import (
    IntervalGate,
    _run_interval_gates_once,
    _tick_interval_gates,
    build_interval_gates,
    seed_interval_clocks,
)

# (gate name, config.scheduler field). ``None`` marks a gate whose interval is
# not a config field: `travel-timezone` reads the module constant
# TRAVEL_TZ_CHECK_INTERVAL, `status-write` a literal 60, and
# `backup-stale-alert` and `whatsapp-pairing` are not interval gates at all
# (both run on every tick — `backup-stale-alert` is in the table only so its
# position, immediately after the snapshot gate, stays stated in one place).
EXPECTED_BINDINGS: list[tuple[str, str | None]] = [
    # Added after the baseline extraction: the admin page's scheduler badge
    # (ISSUE-1536), first so no other gate of the pass can delay it.
    ("loop-alive", None),
    ("briefings", "briefing_check_interval"),
    ("shared-blocks", "briefing_check_interval"),
    # Added after the baseline extraction: shared-block Run now (ISSUE-700).
    ("shared-block-request", None),
    # Health document extraction, handed off by the web process (ISSUE-697).
    ("health-extract-request", None),
    # An avatar or bot icon uploaded in the web UI, handed off the same way (ISSUE-1506).
    ("avatar-upload", None),
    # The money classifier pass over a committed import, handed off the same way.
    ("money-classify-request", None),
    # A statement conversion that needs the model, handed off the same way.
    ("money-convert-request", None),
    # A connected mail account's connection test, handed off by Settings.
    ("mail-account-test-request", None),
    # The test of the bot's own mailbox, handed off by the admin page.
    ("mail-probe-request", None),
    # Added after the baseline extraction: web-raised pushes (ISSUE-702).
    ("notification-handoff", None),
    ("briefing-triggers", "tasks_file_poll_interval"),
    # #939: the tree watcher, ahead of every gate that asks it (the CRON.md
    # sync in `scheduled-jobs`, `shared-files`, `tasks-file-poll`).
    ("tree-watch", "tree_watch_interval"),
    # Split out of `scheduled-jobs` (#932): the `_module.*` rows on a fixed
    # ten-minute look, ahead of the gate that evaluates them.
    ("module-job-sync", None),
    ("scheduled-jobs", "briefing_check_interval"),
    # Added after the baseline extraction: assignment wakes (assignments spec).
    ("assignments", "briefing_check_interval"),
    ("sleep-cycles", "briefing_check_interval"),
    ("travel-timezone", None),
    ("email-poll", "email_poll_interval"),
    # Added after the baseline extraction: ICS feeds (open-protocol sharing).
    # Each feed carries its own next poll time from `[sharing]`, so the gate
    # is a fixed one-minute look for due feeds.
    ("sharing-ics-poll", None),
    # OCM folder offers left unanswered for `[sharing.ocm] pending_days`:
    # an hourly look, since the window is days.
    ("sharing-ocm-expire", None),
    ("shared-files", "shared_file_check_interval"),
    ("tasks-file-poll", "tasks_file_poll_interval"),
    # Added after the baseline extraction: the Files page's Recent list.
    ("recent-files", "recent_files_interval"),
    ("cleanup", "briefing_check_interval"),
    ("status-write", None),
    ("db-health", "db_health_check_interval"),
    ("doctor", "doctor_check_interval"),
    # Added after the baseline extraction: the Health pane's on-demand run.
    ("doctor-request", None),
    # Added after the baseline extraction: the admin Browsers page's snapshot.
    ("browser-instances", None),
    # The VPN's suspension notices (vpn-failover spec), a fixed minute's look.
    ("vpn-suspension", None),
    # Added after the baseline extraction: model discovery (model-catalogue
    # spec, Stage 4), a fixed 15-minute look; each provider's TTL decides.
    ("model-catalogue", None),
    ("worktree-reap", "worktree_reap_interval"),
    # Finished tasks' scratch directories (ISSUE-1514), a fixed half hour.
    ("scratch-sweep", None),
    ("sandbox-cache-sweep", "sandbox_cache_sweep_interval"),
    ("avatar-import", "avatar_import_interval"),
    # Added after the baseline extraction: the WhatsApp pairing request poll,
    # `fixed_interval=0` like `backup-stale-alert` and for the same
    # clock-bypass reason. See `tests/test_whatsapp_pairing_poll.py`.
    ("whatsapp-requests", None),
    ("room-notices", None),
    # Entries owed to the mail log of an account nobody reads.
    ("mail-log", None),
    # The daily list of mail an account that answers strangers did not answer.
    ("mail-digest", None),
    ("room-offers", None),
    ("phone-room-backfill", None),
    # Turns that ended on a question nobody approved (ISSUE-1543).
    ("closed-question-index", None),
    # The review of the outbound record, an hourly look; the last one decides.
    ("traffic-review", None),
    # The string catalog's translator (i18n-catalog spec, Stage 3).
    ("i18n-translate", None),
    ("whatsapp-pairing", None),
    ("skill-overlay-reindex", "skill_overlay_reindex_interval"),
    # Memory retention, out of the sleep cycle's write path (ISSUE-1079): a
    # fixed daily look, beside the overlay reindex and for the same reason.
    ("memory-maintenance", None),
    ("vault-retire", None),
    ("credential-backup", "credential_backup_interval"),
    ("credential-maintenance", None),
    # Added after the baseline extraction: relic files and rows brought into step.
    ("relics-reconcile", None),
    ("operator-persona", None),
    ("db-backup", "db_backup_interval"),
    ("backup-stale-alert", None),
    ("scheduler-stats", "scheduler_stats_interval"),
    ("host-pressure-breadcrumb", "host_pressure_breadcrumb_interval_seconds"),
    ("host-pressure-sample", "host_pressure_sample_interval_seconds"),
    ("heartbeats", "heartbeat_check_interval"),
    ("push-dispatch", None),
]

# The ones that read a briefing key for something that is not a briefing. Named
# here rather than merely tolerated, so a reader meeting the table knows the
# mismatch is a preserved fact and not an accident of the extraction. The
# `assignments` gate joined later; the spec puts it on the same interval.
KNOWN_FIELD_MISMATCHES = {
    "shared-blocks",
    "scheduled-jobs",
    "assignments",
    "sleep-cycles",
    "cleanup",
}

# Backgrounded via `_spawn_background_check`. These names reach the log
# (`background_check_still_running name=%s`) and key the in-flight registry, so
# they are not free to change.
EXPECTED_BACKGROUND = {
    "push-dispatch",
    "credential-backup",
    "credential-maintenance",
    "relics-reconcile",
    "whatsapp-requests",
    "room-notices",
    "mail-log",
    "mail-digest",
    "room-offers",
    "phone-room-backfill",
    "closed-question-index",
    "traffic-review",
    "i18n-translate",
    "assignments",
    "sleep-cycles",
    "travel-timezone",
    "email-poll",
    "sharing-ics-poll",
    "recent-files",
    "db-health",
    "doctor",
    "browser-instances",
    "vpn-suspension",
    "model-catalogue",
    "worktree-reap",
    "scratch-sweep",
    "sandbox-cache-sweep",
    "avatar-import",
    "skill-overlay-reindex",
    "memory-maintenance",
    "vault-retire",
    "operator-persona",
    "db-backup",
    "heartbeats",
}

EXPECTED_OVERLAP_EXPECTED = {
    "push-dispatch",
    "browser-instances",
    "sleep-cycles",
    "travel-timezone",
    "email-poll",
    "sharing-ics-poll",
    # A first pass over a large home on the mount.
    "recent-files",
    "heartbeats",
    # A language's first pass runs minutes of model calls; a tick finding it alive is normal.
    "i18n-translate",
}

# What `run_scheduler` ran inline before the change, in its own source order.
EXPECTED_ONE_SHOT = [
    "briefings",
    "shared-blocks",
    # #932: was inside `scheduled-jobs`, so a one-shot run still syncs it first.
    "module-job-sync",
    "scheduled-jobs",
    "sleep-cycles",
    "travel-timezone",
    "email-poll",
    "shared-files",
    "tasks-file-poll",
    "vault-retire",
    "operator-persona",
    "heartbeats",
]


def _gates(config: Config | None = None) -> list[IntervalGate]:
    return build_interval_gates(config if config is not None else Config())


def _by_name(config: Config | None = None) -> dict[str, IntervalGate]:
    return {g.name: g for g in _gates(config)}


# ---------------------------------------------------------------------------
# The bindings
# ---------------------------------------------------------------------------


class TestTheFieldBindings:
    def test_the_table_matches_the_pre_change_bindings_in_order(self):
        """Names *and* field bindings *and* order, as one list comparison.

        Set equality would pass on a reordering, and some gates depend on the
        order — `shared-files` runs before `tasks-file-poll` so the poller finds
        the files in place.
        """
        assert [(g.name, g.field) for g in _gates()] == EXPECTED_BINDINGS

    def test_only_the_named_gates_read_the_briefing_interval_for_something_else(self):
        briefing_readers = {
            g.name for g in _gates() if g.field == "briefing_check_interval"
        }
        assert briefing_readers == {"briefings"} | KNOWN_FIELD_MISMATCHES

    def test_every_named_field_exists_on_the_scheduler_config(self):
        """The binding is `getattr(config.scheduler, field)`, so a typo would be
        an AttributeError on a tick rather than at import."""
        sched_config = SchedulerConfig()
        for gate in _gates():
            if gate.field is None:
                continue
            assert hasattr(sched_config, gate.field), gate.name

    def test_a_fieldless_gate_states_a_fixed_interval(self):
        for gate in _gates():
            if gate.field is None:
                assert gate.fixed_interval is not None, gate.name

    def test_the_interval_is_derived_from_the_field_not_restated(self):
        config = Config(scheduler=SchedulerConfig(briefing_check_interval=4242))
        by_name = {g.name: g for g in build_interval_gates(config)}
        for name in {"briefings"} | KNOWN_FIELD_MISMATCHES:
            assert by_name[name].interval(config) == 4242, name

    def test_the_travel_gate_reads_the_module_constant(self):
        assert (
            _by_name()["travel-timezone"].interval(Config())
            == sched.TRAVEL_TZ_CHECK_INTERVAL
        )

    def test_module_jobs_sync_every_ten_minutes_from_the_first_tick(self):
        """#932. Not every tick (each pass touches every user's module
        directories on the mount) and not hourly (a new user's first feeds
        poll and a Garmin backfill wait on the seed)."""
        gate = _by_name()["module-job-sync"]
        assert gate.interval(Config()) == 600 == sched.MODULE_JOB_SYNC_INTERVAL
        assert gate.seed(Config()) == 0.0
        assert gate.enabled(Config()) is True
        assert not gate.background
        assert gate.one_shot
        assert gate.on_error and gate.one_shot_on_error

    def test_the_tree_watch_runs_only_on_the_nextcloud_mount(self, tmp_path):
        """#939. Inline, so its pass finishes before the consumers below it in
        the same tick read the generations it moved."""
        from istota.config import NextcloudConfig

        gate = _by_name()["tree-watch"]
        assert gate.interval(Config()) == 30
        assert not gate.background and not gate.one_shot
        assert gate.enabled(Config()) is False
        mounted = Config(
            nextcloud=NextcloudConfig(url="https://cloud.example.com", username="istota"),
            workspace_path=tmp_path, workspace_mount_path=tmp_path,
        )
        assert gate.enabled(mounted) is True
        mounted.scheduler.tree_watch_interval = 0
        assert gate.enabled(mounted) is False

    def test_the_status_file_keeps_its_literal_sixty_seconds(self):
        assert _by_name()["status-write"].interval(Config()) == 60

    def test_the_operator_persona_gate_runs_every_five_minutes_in_the_background(self):
        gate = _by_name()["operator-persona"]
        assert gate.interval(Config()) == 300
        assert gate.background
        assert not gate.overlap_expected
        assert gate.one_shot

    def test_relics_are_reconciled_every_hour_in_the_background(self, monkeypatch, tmp_path):
        from istota.relics import store

        config = Config(db_path=tmp_path / "istota.db")
        gate = _by_name(config)["relics-reconcile"]
        assert gate.interval(config) == 3600
        assert gate.background and not gate.one_shot
        seen = []
        monkeypatch.setattr(store, "reconcile", lambda path: seen.append(path))
        gate.run(0.0)
        assert seen == [config.db_path]
        # Off stops making and opening them; what is on disk is still kept in step.
        config.relics.enabled = False
        assert gate.enabled(config) is True

    def test_the_model_catalogue_gate_looks_every_fifteen_minutes_in_the_background(self, monkeypatch):
        from istota.llm import discovery

        gate = _by_name()["model-catalogue"]
        assert gate.interval(Config()) == 15 * 60 == discovery.REFRESH_INTERVAL_SECONDS
        assert gate.background
        assert not gate.one_shot
        assert gate.enabled(Config()) is True
        seen = []
        monkeypatch.setattr(discovery, "refresh_all", lambda config: seen.append(config))
        config = Config()
        {g.name: g for g in build_interval_gates(config)}["model-catalogue"].run(0.0)
        assert seen == [config]

    def test_the_traffic_review_looks_every_hour_where_it_is_on(self, monkeypatch):
        from istota.outbound import review

        config = Config()
        gate = _by_name(config)["traffic-review"]
        assert gate.interval(config) == 3600 and gate.background and not gate.one_shot
        assert gate.enabled(config) is False
        config.traffic.review = True
        assert gate.enabled(config) is True
        seen = []
        monkeypatch.setattr(review, "run_due", lambda config: seen.append(config))
        gate.run(0.0)
        assert seen == [config]

    def test_the_operator_persona_gate_needs_a_file_root(self, tmp_path):
        gate = _by_name()["operator-persona"]
        assert not gate.enabled(Config())
        assert gate.enabled(Config(workspace_path=tmp_path))


class TestTheDispatchShape:
    def test_the_background_set_is_unchanged(self):
        assert {g.name for g in _gates() if g.background} == EXPECTED_BACKGROUND

    def test_the_overlap_expected_set_is_unchanged(self):
        assert {
            g.name for g in _gates() if g.overlap_expected
        } == EXPECTED_OVERLAP_EXPECTED

    def test_overlap_expected_implies_background(self):
        """It is an argument to `_spawn_background_check`; on a synchronous gate
        it would be a field nothing reads."""
        for gate in _gates():
            if gate.overlap_expected:
                assert gate.background, gate.name

    def test_the_one_shot_set_and_order_match_what_run_scheduler_ran(self):
        assert [g.name for g in _gates() if g.one_shot] == EXPECTED_ONE_SHOT


class TestTheClockSeeds:
    def test_most_gates_are_due_on_the_first_tick(self):
        config = Config()
        seeded_elsewhere = {"doctor", "scheduler-stats", "db-backup", "vault-retire", "credential-backup"}
        for gate in _gates(config):
            if gate.name in seeded_elsewhere:
                continue
            assert gate.seed(config) == 0.0, gate.name

    def test_the_vault_retire_clock_starts_at_now(self):
        """The startup migration already attempted the final import."""
        config = Config()
        before = time.time()
        seeded = _by_name(config)["vault-retire"].seed(config)
        assert before <= seeded <= time.time()

    def test_the_stats_clock_starts_at_now(self):
        """Seeded to now, not 0: a stats line emitted while startup state is
        still hydrating is noise."""
        config = Config()
        by_name = {g.name: g for g in build_interval_gates(config)}
        # `seed` is a callable evaluated here, not at table construction, so the
        # window is taken around the calls rather than around the build.
        before = time.time()
        value = by_name["scheduler-stats"].seed(config)
        after = time.time()
        # Bounded both ways: `>= before` alone passes a seed of
        # `time.time() + 86400`, which would hold the first line for a day.
        assert before <= value <= after

    def test_the_first_doctor_sweep_comes_soon_after_boot(self):
        """Not at once, since the boot run just swept, and not a whole interval
        later: the boot run leaves out the devbox checks, whose containers start
        after the daemon, and the first sweep is what answers them."""
        config = Config()
        interval = config.scheduler.doctor_check_interval
        by_name = {g.name: g for g in build_interval_gates(config)}
        before = time.time()
        seed = by_name["doctor"].seed(config)
        after = time.time()
        first_sweep = seed + interval
        assert before + sched.DOCTOR_FIRST_SWEEP_DELAY <= first_sweep <= after + sched.DOCTOR_FIRST_SWEEP_DELAY
        assert sched.DOCTOR_FIRST_SWEEP_DELAY <= 600

    def test_the_backup_clock_is_seeded_from_the_persisted_stamp(self, monkeypatch):
        """Not 0. Without this the clock reset every boot and a host deploying
        more than once a day never backed up."""
        from istota.maintenance import db_backup

        monkeypatch.setattr(db_backup, "last_backup_time", lambda config: 1234.5)
        config = Config()
        by_name = {g.name: g for g in build_interval_gates(config)}
        assert by_name["db-backup"].seed(config) == 1234.5

    def test_seed_interval_clocks_covers_every_gate_exactly_once(self):
        config = Config()
        gates = build_interval_gates(config)
        clocks = seed_interval_clocks(gates, config)
        assert sorted(clocks) == sorted(g.name for g in gates)
        assert len(clocks) == len(gates)


class TestTheEnablingConditions:
    """Everything in the gate condition that is not the clock.

    A `bool(interval)` term belongs here rather than in the interval, because an
    interval of 0 otherwise reads as "due every tick" instead of "off".
    """

    @pytest.mark.parametrize(
        "name,field",
        [
            ("doctor", "doctor_check_interval"),
            ("scheduler-stats", "scheduler_stats_interval"),
            ("host-pressure-breadcrumb", "host_pressure_breadcrumb_interval_seconds"),
            ("host-pressure-sample", "host_pressure_sample_interval_seconds"),
            # A rehearsal import of a bare-metal install writes 0 for these to
            # switch them off; before that, 0 meant every tick.
            ("heartbeats", "heartbeat_check_interval"),
            ("tasks-file-poll", "tasks_file_poll_interval"),
            ("briefing-triggers", "tasks_file_poll_interval"),
            # 0 ran one after another without a pause (#1350).
            ("credential-backup", "credential_backup_interval"),
            ("db-health", "db_health_check_interval"),
        ],
    )
    def test_a_zero_interval_disables_rather_than_firing_every_tick(self, name, field):
        off = Config(scheduler=SchedulerConfig(**{field: 0}))
        on = Config(scheduler=SchedulerConfig(**{field: 60}))
        gate = {g.name: g for g in build_interval_gates(off)}[name]
        assert gate.enabled(off) is False
        assert gate.enabled(on) is True

    @pytest.mark.parametrize("interval", [0, -1])
    def test_credential_backups_switched_off_never_run(self, monkeypatch, interval):
        """#1350, through the tick that ran a backup for every finished one."""
        from istota.credentials import backup_export

        ran = []
        monkeypatch.setattr(backup_export, "run_all", lambda config: ran.append(1))
        config = Config(scheduler=SchedulerConfig(credential_backup_interval=interval))
        gates = [g for g in build_interval_gates(config) if g.name == "credential-backup"]
        inflight: dict = {}
        for tick in range(3):
            _tick_interval_gates(gates, {"credential-backup": 0.0}, config, 1e9 + tick, inflight)
            for thread in inflight.values():
                thread.join()
        assert ran == []

    def test_the_unconditional_gates_are_unconditional(self):
        config = Config()
        always = {
            "briefings",
            "shared-blocks",
            "briefing-triggers",
            "scheduled-jobs",
            "sleep-cycles",
            "tasks-file-poll",
            "cleanup",
            "status-write",
            "db-health",
            "heartbeats",
        }
        by_name = {g.name: g for g in build_interval_gates(config)}
        for name in always:
            assert by_name[name].enabled(config) is True, name

    def test_the_shared_file_organizer_needs_the_mount(self, tmp_path):
        """Local-workspace spec, stage 3: without the mount the organizer has
        nothing to organize and only spends a PROPFIND per root entry."""
        gate = _by_name()["shared-files"]
        nc = NextcloudConfig(url="https://cloud.example", username="bot")
        local = Config(nextcloud=nc, workspace_path=tmp_path)
        mounted = Config(
            nextcloud=nc, workspace_path=tmp_path, workspace_mount_path=tmp_path,
        )
        assert gate.enabled(Config(workspace_path=tmp_path)) is False
        assert gate.enabled(local) is False
        assert gate.enabled(mounted) is True
        mounted.scheduler = SchedulerConfig(shared_file_check_interval=0)
        assert gate.enabled(mounted) is False

    def test_travel_follows_the_location_switch(self):
        gate = _by_name()["travel-timezone"]
        off = Config()
        off.location.enabled = False
        on = Config()
        on.location.enabled = True
        assert gate.enabled(off) is False
        assert gate.enabled(on) is True

    def test_assignments_run_with_no_experimental_flag(self):
        gate = _by_name()["assignments"]
        assert gate.enabled(Config()) is True
        # Off the dispatch thread: it sends notices and touches the mount.
        assert gate.background
        assert not gate.overlap_expected
        assert not gate.one_shot

    def test_email_follows_the_email_switch(self):
        gate = _by_name()["email-poll"]
        off = Config()
        off.email.enabled = False
        on = Config()
        on.email.enabled = True
        assert gate.enabled(off) is False
        assert gate.enabled(on) is True

    def test_worktree_reap_needs_all_four_terms(self, tmp_path):
        gate = _by_name()["worktree-reap"]

        def _config(**overrides):
            dev = DeveloperConfig(
                enabled=True,
                repos_dir=str(tmp_path / "repos"),
                worktree_reap_enabled=True,
            )
            for key, value in overrides.items():
                setattr(dev, key, value)
            return Config(
                developer=dev,
                scheduler=SchedulerConfig(worktree_reap_interval=60),
            )

        assert gate.enabled(_config()) is True
        assert gate.enabled(_config(enabled=False)) is False
        assert gate.enabled(_config(repos_dir="")) is False
        assert gate.enabled(_config(worktree_reap_enabled=False)) is False
        off = _config()
        off.scheduler.worktree_reap_interval = 0
        assert gate.enabled(off) is False

    def test_scratch_sweep_needs_a_repos_tree(self, tmp_path):
        gate = _by_name()["scratch-sweep"]

        def _config(enabled=True, repos_dir=str(tmp_path / "repos")):
            return Config(developer=DeveloperConfig(enabled=enabled, repos_dir=repos_dir))

        assert gate.enabled(_config()) is True
        assert gate.enabled(_config(enabled=False)) is False
        assert gate.enabled(_config(repos_dir="")) is False

    def test_avatar_import_needs_web_nextcloud_and_the_switch(self):
        gate = _by_name()["avatar-import"]

        def _config(*, web=True, url="https://nc.invalid", switch=True):
            return Config(
                web=WebConfig(enabled=web, avatar_import_from_nextcloud=switch),
                nextcloud=NextcloudConfig(url=url),
                scheduler=SchedulerConfig(avatar_import_interval=60),
            )

        assert gate.enabled(_config()) is True
        assert gate.enabled(_config(web=False)) is False
        assert gate.enabled(_config(url="")) is False
        assert gate.enabled(_config(switch=False)) is False
        no_interval = _config()
        no_interval.scheduler.avatar_import_interval = 0
        assert gate.enabled(no_interval) is False

    def test_vault_retire_stops_after_the_marker(self, tmp_path):
        from istota import db
        path = tmp_path / "test.db"
        db.init_db(path)
        config = Config(db_path=path, users={"alice": UserConfig(vault_path="v.kdbx")},
                        scheduler=SchedulerConfig())
        gate = _by_name(config)["vault-retire"]
        assert "vault-sync" not in _by_name(config)
        assert gate.enabled(config)
        assert gate.field is None
        assert gate.interval(config) == 3600
        with db.get_db(path) as conn:
            db.kv_set(conn, "alice", "_credential_migration", "vault_retired", "{}")
        assert not gate.enabled(config)

    def test_overlay_reindex_needs_memory_search_and_a_mount(self, tmp_path):
        gate = _by_name()["skill-overlay-reindex"]

        def _config(*, enabled=True, auto=True, mount=True):
            return Config(
                memory_search=MemorySearchConfig(
                    enabled=enabled, auto_index_memory_files=auto
                ),
                workspace_path=(tmp_path / "mount") if mount else None,
                scheduler=SchedulerConfig(skill_overlay_reindex_interval=60),
            )

        assert gate.enabled(_config()) is True
        assert gate.enabled(_config(enabled=False)) is False
        assert gate.enabled(_config(auto=False)) is False
        assert gate.enabled(_config(mount=False)) is False
        no_interval = _config()
        no_interval.scheduler.skill_overlay_reindex_interval = 0
        assert gate.enabled(no_interval) is False

    def test_the_cache_sweep_needs_a_resolvable_root(self, monkeypatch, tmp_path):
        gate = _by_name()["sandbox-cache-sweep"]
        config = Config(
            security=SecurityConfig(sandbox_cache_sweep_enabled=True),
            scheduler=SchedulerConfig(sandbox_cache_sweep_interval=60),
        )
        monkeypatch.setattr(
            sched, "sandbox_cache_sweep_targets", lambda c: [(tmp_path, None)]
        )
        assert gate.enabled(config) is True
        monkeypatch.setattr(sched, "sandbox_cache_sweep_targets", lambda c: [])
        assert gate.enabled(config) is False

    @pytest.mark.parametrize("name", ["db-backup", "backup-stale-alert"])
    def test_the_backup_gates_follow_the_backup_switch(self, name):
        gate = _by_name()[name]
        on = Config(
            scheduler=SchedulerConfig(db_backup_enabled=True, db_backup_interval=60)
        )
        off = Config(
            scheduler=SchedulerConfig(db_backup_enabled=False, db_backup_interval=60)
        )
        no_interval = Config(
            scheduler=SchedulerConfig(db_backup_enabled=True, db_backup_interval=0)
        )
        assert gate.enabled(on) is True
        assert gate.enabled(off) is False
        assert gate.enabled(no_interval) is False


# ---------------------------------------------------------------------------
# The runner, driven by a fake clock
# ---------------------------------------------------------------------------


def _recording_gate(name, *, interval, **kwargs):
    seen: list[float] = []

    def _run(now: float) -> None:
        seen.append(now)

    return IntervalGate(name=name, run=_run, fixed_interval=interval, **kwargs), seen


# A fake clock has to start somewhere above the seeds, because the seeds are
# wall-clock values: a gate seeded 0.0 is "due on the first tick" only because
# the real `now` is ~1.8e9. A fake drive starting at 0.0 would make every such
# gate wait out its first interval, which is the opposite of what the seeding
# says.
CLOCK_BASE = 2_000_000.0


def _drive(gates, config, times):
    clocks = seed_interval_clocks(gates, config)
    inflight: dict[str, threading.Thread] = {}
    for now in times:
        _tick_interval_gates(gates, clocks, config, float(now), inflight)
    return clocks


class TestTheRunnerOverAFakeClock:
    def test_a_zero_seed_is_due_on_the_first_tick(self):
        """What "seeded to 0" buys, stated as behaviour rather than as a value.

        `now` is wall-clock, so a clock of 0.0 is always more than any interval
        in the past — a fresh daemon sweeps immediately instead of waiting out
        its first interval.
        """
        gate, seen = _recording_gate("day", interval=86400)
        _drive([gate], Config(), [CLOCK_BASE])
        assert seen == [CLOCK_BASE]

    def test_a_gate_fires_once_per_interval(self):
        gate, seen = _recording_gate("ten", interval=10)
        _drive([gate], Config(), [CLOCK_BASE + i for i in range(0, 51)])
        assert seen == [CLOCK_BASE + t for t in (0, 10, 20, 30, 40, 50)]

    def test_two_intervals_keep_independent_clocks(self):
        fast, fast_seen = _recording_gate("fast", interval=2)
        slow, slow_seen = _recording_gate("slow", interval=5)
        _drive([fast, slow], Config(), [CLOCK_BASE + i for i in range(0, 11)])
        assert fast_seen == [CLOCK_BASE + t for t in (0, 2, 4, 6, 8, 10)]
        assert slow_seen == [CLOCK_BASE + t for t in (0, 5, 10)]

    def test_a_zero_interval_gate_fires_on_every_tick(self):
        """`backup-stale-alert`'s shape: it ran unconditionally each tick and
        still does."""
        gate, seen = _recording_gate("every", interval=0)
        _drive([gate], Config(), [CLOCK_BASE + i for i in range(0, 5)])
        assert seen == [CLOCK_BASE + t for t in range(0, 5)]

    def test_a_disabled_gate_never_fires_and_its_clock_never_moves(self):
        gate, seen = _recording_gate("off", interval=1, enabled=lambda c: False)
        clocks = _drive([gate], Config(), [CLOCK_BASE + i for i in range(0, 10)])
        assert seen == []
        assert clocks["off"] == 0.0

    def test_a_seed_of_now_holds_the_first_fire_for_a_full_interval(self):
        gate, seen = _recording_gate("later", interval=10, seed=lambda c: 100.0)
        _drive([gate], Config(), (100.0, 105.0, 109.0, 110.0, 120.0))
        assert seen == [110.0, 120.0]

    def test_gates_run_in_table_order_within_one_tick(self):
        order: list[str] = []
        gates = [
            IntervalGate(
                name=name,
                run=lambda now, n=name: order.append(n),
                fixed_interval=0,
            )
            for name in ("a", "b", "c", "d")
        ]
        _drive(gates, Config(), [CLOCK_BASE])
        assert order == ["a", "b", "c", "d"]


def _raise(now):
    raise RuntimeError("boom")


class TestTheRunnersErrorPolicy:
    def test_a_failing_gate_is_logged_and_the_tick_continues(self, caplog):
        after: list[str] = []
        gates = [
            IntervalGate(
                name="bad",
                run=_raise,
                fixed_interval=0,
                on_error="Error checking things: %s",
            ),
            IntervalGate(
                name="after",
                run=lambda now: after.append("ran"),
                fixed_interval=0,
            ),
        ]
        with caplog.at_level(logging.ERROR, logger="istota.scheduler"):
            _drive(gates, Config(), [CLOCK_BASE])
        assert after == ["ran"]
        assert any(
            "Error checking things: boom" in r.getMessage() for r in caplog.records
        )

    def test_the_clock_advances_even_when_the_body_raised(self):
        """What the inline gates did: `last_x = now` sat after the try/except,
        so a failing check waited out its interval rather than retrying every
        tick."""
        gate = IntervalGate(
            name="bad", run=_raise, fixed_interval=10, on_error="Error: %s"
        )
        clocks = _drive([gate], Config(), [CLOCK_BASE])
        assert clocks["bad"] == CLOCK_BASE

    def test_a_gate_with_no_on_error_propagates(self):
        """The bare `_spawn_background_check` call sites had no guard, and this
        preserves that rather than quietly widening it."""
        gate = IntervalGate(name="bare", run=_raise, fixed_interval=0)
        with pytest.raises(RuntimeError):
            _drive([gate], Config(), [CLOCK_BASE])


def _sync_spawn(recorder):
    def _spawn(name, fn, inflight, *, overlap_expected=False):
        recorder.append((name, overlap_expected))
        fn()
        return True

    return _spawn


class TestBackgroundDispatch:
    def test_a_background_gate_goes_through_spawn_background_check(self, monkeypatch):
        spawned: list[tuple[str, bool]] = []
        monkeypatch.setattr(sched, "_spawn_background_check", _sync_spawn(spawned))
        ran: list[float] = []
        gate = IntervalGate(
            name="bg",
            run=lambda now: ran.append(now),
            fixed_interval=0,
            background=True,
            overlap_expected=True,
        )
        _drive([gate], Config(), [CLOCK_BASE])
        assert spawned == [("bg", True)]
        assert ran == [CLOCK_BASE]

    def test_the_real_table_spawns_exactly_the_background_set(self, monkeypatch):
        """Names and overlap flags as they reach `_spawn_background_check`.

        Every gate is forced enabled and its body replaced with a recorder, so
        this exercises the runner's dispatch decision and nothing else.
        """
        spawned: list[tuple[str, bool]] = []
        monkeypatch.setattr(sched, "_spawn_background_check", _sync_spawn(spawned))
        config = Config()
        gates = [
            replace(g, run=lambda now: None, enabled=lambda c: True, seed=lambda c: 0.0)
            for g in build_interval_gates(config)
        ]
        _drive(gates, config, [CLOCK_BASE])
        assert {name for name, _ in spawned} == EXPECTED_BACKGROUND
        assert {
            name for name, overlap in spawned if overlap
        } == EXPECTED_OVERLAP_EXPECTED


class TestTheRealTableOverAFakeClock:
    """The whole table, driven for an hour of fake time.

    Bodies are replaced with recorders and every gate forced enabled, so what is
    under test is the runner against the real rows — not what any check does.

    Read the two cases below for what they are. Each derives its expectation
    from the same accessors the runner calls, so neither can catch a row that
    binds the wrong field or is stated in the wrong position; that is
    `EXPECTED_BINDINGS`' job and it does it as a literal. What these catch is a
    runner that miscounts (`>` for `>=`, a clock that does not advance) or one
    that sorts or buckets the rows instead of walking them.
    """

    TICKS = 121
    STEP = 30  # one hour of fake time

    def _prepare(self, monkeypatch):
        seen: dict[str, list[float]] = {}
        order: list[str] = []

        def _make(name):
            seen[name] = []

            def _run(now, n=name):
                seen[n].append(now)
                order.append(n)

            return _run

        monkeypatch.setattr(
            sched, "_spawn_background_check", _sync_spawn([])
        )
        config = Config()
        gates = [
            replace(g, run=_make(g.name), enabled=lambda c: True)
            for g in build_interval_gates(config)
        ]
        return config, gates, seen, order

    def test_each_gate_fires_at_its_own_declared_cadence(self, monkeypatch):
        config, gates, seen, _ = self._prepare(monkeypatch)
        clocks = seed_interval_clocks(gates, config)
        for i in range(self.TICKS):
            _tick_interval_gates(
                gates, clocks, config, CLOCK_BASE + i * self.STEP, {}
            )

        for gate in gates:
            fired = seen[gate.name]
            if gate.seed(config) > 0:
                # `doctor` and `scheduler-stats` seed at wall-clock now, far
                # ahead of this fake clock, so they never come due. That is the
                # seeding those two rows exist to state.
                assert fired == [], gate.name
                continue
            expected = []
            last = gate.seed(config)
            interval = gate.interval(config)
            for i in range(self.TICKS):
                now = CLOCK_BASE + i * self.STEP
                if now - last >= interval:
                    expected.append(now)
                    last = now
            assert fired == expected, gate.name

    def test_the_runner_walks_the_rows_rather_than_sorting_them(self, monkeypatch):
        """Within any tick where several gates are due, table order holds.

        `rank` comes off the same list being driven, so this says nothing about
        whether the table is in the *right* order — only that the runner does
        not reorder it. Checked across the whole drive rather than on one tick,
        because a runner that sorted or bucketed would still pass a single-tick
        check.
        """
        config, gates, _, order = self._prepare(monkeypatch)
        rank = {g.name: i for i, g in enumerate(gates)}
        clocks = seed_interval_clocks(gates, config)
        for i in range(self.TICKS):
            order.clear()
            _tick_interval_gates(
                gates, clocks, config, CLOCK_BASE + i * self.STEP, {}
            )
            ranks = [rank[n] for n in order]
            assert ranks == sorted(ranks), f"tick {i}: {order}"


# ---------------------------------------------------------------------------
# The one-shot path
# ---------------------------------------------------------------------------


def _recorded_table(config, order):
    return [
        replace(g, run=lambda now, n=g.name: order.append(n))
        for g in build_interval_gates(config)
    ]


class TestTheOneShotRunner:
    def test_it_runs_exactly_the_one_shot_gates_in_table_order(self, tmp_path):
        from istota import db
        path = tmp_path / "test.db"
        db.init_db(path)
        order: list[str] = []
        config = Config()
        config.location.enabled = True
        config.email.enabled = True
        config.db_path = path
        config.users = {"alice": UserConfig(vault_path="vault.kdbx")}
        config.workspace_path = Path("/srv/files")
        config.nextcloud = NextcloudConfig(url="https://cloud.example", username="bot")
        config.workspace_mount_path = Path("/srv/files")
        _run_interval_gates_once(_recorded_table(config, order), config)
        assert order == EXPECTED_ONE_SHOT

    def test_it_honours_the_enabling_conditions(self):
        order: list[str] = []
        config = Config()
        config.location.enabled = False
        config.email.enabled = False
        _run_interval_gates_once(_recorded_table(config, order), config)
        assert order == [
            n
            for n in EXPECTED_ONE_SHOT
            if n not in {
                "travel-timezone", "email-poll", "vault-retire", "operator-persona",
                "shared-files",
            }
        ]

    def test_it_never_backgrounds(self, monkeypatch):
        """One-shot mode has no dispatch loop to starve, and a daemon thread
        would die with the process before it finished."""
        spawned: list[str] = []
        monkeypatch.setattr(
            sched,
            "_spawn_background_check",
            lambda name, fn, inflight, **kw: spawned.append(name),
        )
        config = Config()
        _run_interval_gates_once(_recorded_table(config, []), config)
        assert spawned == []

    def test_it_ignores_clocks_and_intervals(self):
        """A single pass runs every one-shot gate it has, whatever the interval
        says — which is what `run_scheduler` did with no clocks at all."""
        order: list[str] = []
        config = Config(scheduler=SchedulerConfig(briefing_check_interval=10**9))
        _run_interval_gates_once(_recorded_table(config, order), config)
        assert "briefings" in order

    def test_the_two_bare_one_shot_gates_still_propagate(self):
        """`check_briefings` and `check_scheduled_jobs` were unguarded in
        `run_scheduler`, so a failure there aborted the pass — while the daemon
        loop logged past both. That asymmetry is what the two error fields
        exist to preserve.
        """
        by_name = _by_name()
        for name in ("briefings", "scheduled-jobs"):
            assert by_name[name].one_shot_on_error is None, name
            assert by_name[name].on_error is not None, name

    def test_a_one_shot_gate_with_a_message_is_logged_not_raised(self, caplog):
        after: list[str] = []
        gates = [
            IntervalGate(
                name="loud",
                run=_raise,
                fixed_interval=0,
                one_shot=True,
                one_shot_on_error="Error doing the thing: %s",
            ),
            IntervalGate(
                name="after",
                run=lambda now: after.append("ran"),
                fixed_interval=0,
                one_shot=True,
            ),
        ]
        with caplog.at_level(logging.ERROR, logger="istota.scheduler"):
            _run_interval_gates_once(gates, Config())
        assert after == ["ran"]
        assert any("Error doing the thing" in r.getMessage() for r in caplog.records)

    def test_a_one_shot_gate_with_no_message_propagates(self):
        gate = IntervalGate(
            name="bare", run=_raise, fixed_interval=0, one_shot=True
        )
        with pytest.raises(RuntimeError):
            _run_interval_gates_once([gate], Config())


# ---------------------------------------------------------------------------
# The pin: neither loop may state a gate again
# ---------------------------------------------------------------------------


class TestNeitherLoopRestatesAGate:
    """A grep-shaped guard, in the shape `tests/test_lint_scope.py` uses.

    The audit's premise is that ten prose "this is a copy of X" comments did not
    stop the copies drifting. What stops a twenty-third `if now - last_x >=`
    block from appearing in `run_daemon`, or a tenth re-inlined body in
    `run_scheduler`, is a test that fails when one does.
    """

    def _source(self, fn):
        """The function's code with comments removed, via `ast.unparse`.

        A comment naming the shape that was removed — "what used to be
        twenty-two `if now - last_x >= interval` blocks" — is documentation, not
        a relapse, and a raw text search cannot tell the two apart. Splitting on
        `#` would tell them apart and would also truncate at a `#` inside a
        string literal; the AST round trip drops comments and nothing else.
        """
        import ast
        import textwrap

        from tests.support.drift import source_of

        return ast.unparse(ast.parse(textwrap.dedent(source_of(fn))))

    def test_the_daemon_loop_holds_no_named_clock_variables(self):
        import re

        # `pressure_state["last_alert"]` is a cooldown window, not a gate
        # clock, so the pattern is an *assignment* to a bare `last_*` local.
        source = self._source(sched.run_daemon)
        assigned = re.findall(r"^\s*(last_\w+)\s*=", source, re.MULTILINE)
        assert assigned == [], (
            f"run_daemon carries clock locals again ({assigned}) — the gate "
            "clocks live in `seed_interval_clocks`, keyed by gate name"
        )
        # Name-agnostic: a relapse spelled `next_doctor_at` or `doctor_due`
        # passes a `last_`-anchored pattern, and the shape is what matters.
        assert not re.search(r"now\s*-\s*\w+\s*>=", source), (
            "run_daemon states a gate condition again — it belongs in the table"
        )
        assert "_tick_interval_gates(" in source

    def test_the_daemon_loop_spawns_nothing_directly(self):
        """Every background check reaches `_spawn_background_check` through the
        table's `background` flag, so the loop states no spawn of its own."""
        source = self._source(sched.run_daemon)
        assert "_spawn_background_check(" not in source

    def test_the_one_shot_path_re_inlines_no_gate_body(self):
        source = self._source(sched.run_scheduler)
        assert "_run_interval_gates_once(" in source
        for name in (
            "check_briefings(",
            "check_shared_blocks(",
            "check_scheduled_jobs(",
            "_run_sleep_cycles(",
            "check_travel_timezone(",
            "_run_email_poll(",
            "discover_and_organize_shared_files(",
            "poll_all_tasks_files(",
            "_run_heartbeat_checks(",
        ):
            assert name not in source, (
                f"run_scheduler re-inlines {name} — it is a `one_shot` row in "
                "the gate table, and a second copy is how the two paths drift"
            )


# ---------------------------------------------------------------------------
# What a row states, and what a body closes over
# ---------------------------------------------------------------------------


class TestARowMustStateExactlyOneInterval:
    """Both fields absent used to resolve to 0.0 — every tick, on the loop
    thread — which is `backup-stale-alert`'s deliberate shape and not somewhere
    a row should land by omission. Both present states two intervals of which
    only one is read.
    """

    def test_neither_is_refused(self):
        with pytest.raises(ValueError, match="exactly one"):
            IntervalGate(name="mute", run=lambda now: None)

    def test_both_are_refused(self):
        with pytest.raises(ValueError, match="exactly one"):
            IntervalGate(
                name="loud",
                run=lambda now: None,
                field="briefing_check_interval",
                fixed_interval=60,
            )

    def test_every_shipped_row_satisfies_it(self):
        for gate in _gates():
            assert (gate.field is None) != (gate.fixed_interval is None), gate.name


class TestANonPositiveIntervalBypassesTheClock:
    """`backup-stale-alert` had no clock at all before the table.

    `now` is wall-clock, so after a backwards NTP step the stored clock is ahead
    of `now` and `now - clock >= 0` is False — which would skip a check that was
    previously unconditional, for the length of the step.
    """

    def test_it_still_fires_when_the_clock_steps_backwards(self):
        gate, seen = _recording_gate("every", interval=0)
        clocks = seed_interval_clocks([gate], Config())
        config = Config()
        for now in (CLOCK_BASE, CLOCK_BASE + 100, CLOCK_BASE + 40, CLOCK_BASE + 41):
            _tick_interval_gates([gate], clocks, config, now, {})
        assert seen == [
            CLOCK_BASE,
            CLOCK_BASE + 100,
            CLOCK_BASE + 40,
            CLOCK_BASE + 41,
        ]

    def test_a_positive_interval_still_waits_out_a_backwards_step(self):
        """The bypass is scoped to the every-tick row; nothing else changes."""
        gate, seen = _recording_gate("ten", interval=10)
        clocks = seed_interval_clocks([gate], Config())
        config = Config()
        for now in (CLOCK_BASE, CLOCK_BASE + 100, CLOCK_BASE + 40):
            _tick_interval_gates([gate], clocks, config, now, {})
        assert seen == [CLOCK_BASE, CLOCK_BASE + 100]


class TestTheBodiesCloseOverTheDaemonsState:
    """The five state arguments, round-tripped.

    Two of these used to be plain locals rebound in the loop —
    `last_pressure_alert` and `backup_stale_alerted`, each the return value of
    its own helper — and are now dict entries, because a gate body is a closure
    and a rebound local would not reach the caller. That is the one property in
    the change that would fail silently in production: the daemon would keep
    running, the cooldown would keep resetting to its seed, and the alert each
    exists to throttle would fire every tick.
    """

    def _table(self, tmp_path, **state):
        from istota import db

        db_path = tmp_path / "istota.db"
        db.init_db(db_path)
        config = Config(db_path=db_path, workspace_path=tmp_path / "mount")
        return config, build_interval_gates(config, **state)

    def _row(self, gates, name):
        return {g.name: g for g in gates}[name]

    def test_the_pressure_cooldown_round_trips(self, tmp_path, monkeypatch):
        seen: dict = {}

        def _fake(config, pool, *, last_alert, alert_clocks, background_checks, now):
            seen.update(
                last_alert=last_alert,
                alert_clocks=alert_clocks,
                background_checks=background_checks,
                now=now,
                pool=pool,
            )
            return 999.0

        monkeypatch.setattr(sched, "_check_host_pressure", _fake)
        pool = object()
        inflight: dict = {}
        pressure_state = {"last_alert": 0.0, "clocks": {}}
        config, gates = self._table(
            tmp_path,
            pool=pool,
            background_checks=inflight,
            pressure_state=pressure_state,
        )
        row = self._row(gates, "host-pressure-sample")

        row.run(7.0)
        assert pressure_state["last_alert"] == 999.0
        assert seen["last_alert"] == 0.0
        assert seen["now"] == 7.0
        # Identity, not equality: the cooldown windows and the in-flight
        # registry are mutated in place by the callee.
        assert seen["alert_clocks"] is pressure_state["clocks"]
        assert seen["background_checks"] is inflight
        assert seen["pool"] is pool

        row.run(8.0)
        assert seen["last_alert"] == 999.0, (
            "the second tick read the seed again — the cooldown is not "
            "round-tripping and the alert would fire every tick"
        )

    def test_the_backup_stale_flag_round_trips_on_the_persisted_stamp(
        self, tmp_path, monkeypatch
    ):
        from istota.maintenance import db_backup

        seen: dict = {}
        monkeypatch.setattr(db_backup, "last_backup_time", lambda config: 4242.0)

        def _fake(config, now, persisted, already_alerted):
            seen.update(now=now, persisted=persisted, already=already_alerted)
            return True

        monkeypatch.setattr(sched, "_maybe_alert_backup_stale", _fake)
        backup_state = {"alerted": False}
        config, gates = self._table(tmp_path, backup_state=backup_state)
        row = self._row(gates, "backup-stale-alert")

        row.run(11.0)
        assert backup_state["alerted"] is True
        assert seen["already"] is False
        assert seen["now"] == 11.0
        # The *persisted* stamp, never the loop clock — that is the whole point
        # of the check, since the loop clock advances at spawn time while the
        # persisted one only advances on a durable OK run.
        assert seen["persisted"] == 4242.0

        row.run(12.0)
        assert seen["already"] is True, (
            "the second tick read False again — the alert would page every tick "
            "instead of once"
        )

    def test_the_doctor_state_is_the_loops_own_dict(self, tmp_path, monkeypatch):
        seen: list = []
        monkeypatch.setattr(
            sched, "check_doctor", lambda config, state: seen.append(state)
        )
        doctor_state = {"failing": {"runtime.something"}}
        config, gates = self._table(tmp_path, doctor_state=doctor_state)
        self._row(gates, "doctor").run(1.0)
        assert seen and seen[0] is doctor_state, (
            "a copy would lose the transition tracking and re-alert every sweep"
        )

    def test_the_stats_line_gets_the_loops_pool(self, tmp_path, monkeypatch):
        seen: list = []
        monkeypatch.setattr(
            sched, "_emit_scheduler_stats", lambda config, pool: seen.append(pool)
        )
        pool = object()
        config, gates = self._table(tmp_path, pool=pool)
        self._row(gates, "scheduler-stats").run(1.0)
        assert seen and seen[0] is pool

    def test_the_status_file_reads_the_live_pool(self, tmp_path, monkeypatch):
        from istota import status_writer

        seen: list = []
        monkeypatch.setattr(
            status_writer,
            "write_status",
            lambda config, active, fg, bg, *, pending_assignment, pending_module: seen.append(
                (active, fg, bg, pending_assignment, pending_module)),
        )

        class _Pool:
            active_count = 3

        config, gates = self._table(tmp_path, pool=_Pool())
        self._row(gates, "status-write").run(1.0)
        assert seen == [(3, 0, 0, 0, 0)]

    def test_a_body_resolves_its_module_global_at_call_time(
        self, tmp_path, monkeypatch
    ):
        """Not captured at table construction, which is what lets the daemon
        tests patch `sched.check_db_health` and see it take effect."""
        config, gates = self._table(tmp_path)
        row = self._row(gates, "db-health")
        seen: list = []
        monkeypatch.setattr(sched, "check_db_health", lambda c: seen.append(c))
        row.run(1.0)
        assert seen == [config]


class TestTheOneShotPathTouchesNoDaemonState:
    """`run_scheduler` builds the table with none of the five state arguments.

    That is safe only because no `one_shot` row reads any of them. Marking
    `status-write` or `scheduler-stats` one-shot later gives `AttributeError` on
    `None`, and since neither carries a `one_shot_on_error` it would propagate
    and abort the pass rather than log.
    """

    def test_a_full_one_shot_pass_with_no_daemon_state_does_not_raise(
        self, tmp_path, monkeypatch
    ):
        from istota import db

        db_path = tmp_path / "istota.db"
        db.init_db(db_path)
        config = Config(db_path=db_path, workspace_path=tmp_path / "mount")
        config.location.enabled = True
        config.email.enabled = True

        for name in (
            "check_briefings",
            "check_shared_blocks",
            "check_scheduled_jobs",
            "_run_sleep_cycles",
            "check_travel_timezone",
            "_run_email_poll",
            "_run_heartbeat_checks",
        ):
            monkeypatch.setattr(sched, name, lambda *a, **k: [])
        monkeypatch.setattr(
            "istota.shared_file_organizer.discover_and_organize_shared_files",
            lambda config: [],
        )
        monkeypatch.setattr(
            "istota.tasks_file_poller.poll_all_tasks_files", lambda config: []
        )

        # Exactly how `run_scheduler` builds it: no pool, no registries.
        _run_interval_gates_once(build_interval_gates(config), config)

    def test_no_one_shot_row_is_one_that_reads_daemon_state(self):
        daemon_only = {
            "status-write",
            "scheduler-stats",
            "doctor",
            "doctor-request",
            "shared-block-request",
            "health-extract-request",
            "avatar-upload",
            "money-classify-request",
            "money-convert-request",
            "mail-account-test-request",
            "mail-probe-request",
            "notification-handoff",
            "host-pressure-sample",
            "backup-stale-alert",
        }
        assert {g.name for g in _gates() if g.one_shot} & daemon_only == set()


class TestTheOneShotErrorPolicyIsObservedNotJustDeclared:
    """The two bare rows, driven rather than read off the table.

    The declarative version above asserts the field values, which a change that
    flipped both the row and the assertion would satisfy. This one raises out of
    the real `check_briefings` and requires the pass to abort — and, as the
    control on itself, raises out of `check_shared_blocks` in the same position
    and requires it not to.
    """

    def _config(self, tmp_path):
        from istota import db

        db_path = tmp_path / "istota.db"
        db.init_db(db_path)
        return Config(db_path=db_path, workspace_path=tmp_path / "mount")

    def test_a_failing_briefing_sweep_aborts_the_pass(self, tmp_path, monkeypatch):
        config = self._config(tmp_path)
        reached: list[str] = []

        def _boom(db_path, cfg):
            raise RuntimeError("briefings down")

        monkeypatch.setattr(sched, "check_briefings", _boom)
        monkeypatch.setattr(
            sched, "check_shared_blocks", lambda c: reached.append("shared-blocks")
        )
        with pytest.raises(RuntimeError, match="briefings down"):
            _run_interval_gates_once(build_interval_gates(config), config)
        assert reached == [], "a later gate ran after the pass should have aborted"

    def test_a_failing_scheduled_job_sweep_aborts_the_pass(self, tmp_path, monkeypatch):
        config = self._config(tmp_path)
        monkeypatch.setattr(sched, "check_briefings", lambda *a: [])
        monkeypatch.setattr(sched, "check_shared_blocks", lambda c: [])

        def _boom(conn, cfg):
            raise RuntimeError("jobs down")

        monkeypatch.setattr(sched, "check_scheduled_jobs", _boom)
        with pytest.raises(RuntimeError, match="jobs down"):
            _run_interval_gates_once(build_interval_gates(config), config)

    def test_a_failing_shared_block_sweep_does_not(self, tmp_path, monkeypatch, caplog):
        """The control on the two above: same position, guarded row, logged."""
        config = self._config(tmp_path)
        reached: list[str] = []
        monkeypatch.setattr(sched, "check_briefings", lambda *a: [])

        def _boom(cfg):
            raise RuntimeError("blocks down")

        monkeypatch.setattr(sched, "check_shared_blocks", _boom)
        monkeypatch.setattr(
            sched,
            "check_scheduled_jobs",
            lambda conn, cfg: reached.append("scheduled-jobs") or [],
        )
        monkeypatch.setattr(sched, "_run_sleep_cycles", lambda c: None)
        monkeypatch.setattr(sched, "_run_heartbeat_checks", lambda c: None)
        monkeypatch.setattr(
            "istota.shared_file_organizer.discover_and_organize_shared_files",
            lambda cfg: [],
        )
        monkeypatch.setattr(
            "istota.tasks_file_poller.poll_all_tasks_files", lambda cfg: []
        )
        with caplog.at_level(logging.ERROR, logger="istota.scheduler"):
            _run_interval_gates_once(build_interval_gates(config), config)
        assert reached == ["scheduled-jobs"]
        assert any(
            "Error checking shared blocks: blocks down" in r.getMessage()
            for r in caplog.records
        )


def test_credential_maintenance_prunes_history_and_audit(db_path):
    from istota import db
    config = Config(db_path=db_path)
    gate = next(g for g in build_interval_gates(config) if g.name == "credential-maintenance")
    assert gate.fixed_interval == 86400
    with db.get_db(db_path) as conn:
        conn.execute("INSERT INTO credential_audit (user_id, action, actor, at) VALUES ('alice', 'reveal', 'web:alice', datetime('now', '-366 days'))")
        conn.execute(
            """INSERT INTO config_change_requests (status, admin_id, base_digest, document_toml,
               changed_sections_json, secret_names_json, diff_text, created_at)
               VALUES ('applied', 'alice', 'd', '', '[]', '[]', '', '2020-01-01T00:00:00Z')"""
        )
        conn.execute(
            "INSERT INTO network_requests (user_id, host, created_via, status, created_at, decided_at) "
            "VALUES ('alice', 'api.example.com', 'web', 'denied', '2020-01-01T00:00:00Z', '2020-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO secret_links (token_hash, user_id, intent, task_id, room_token, expires_at) "
            "VALUES ('old', 'alice', 'credential', 1, 'r', '2020-01-01 00:00:00.000000')"
        )
        conn.execute(
            "INSERT INTO secret_links (token_hash, user_id, intent, task_id, room_token, expires_at) "
            "VALUES ('live', 'alice', 'credential', 1, 'r', '2999-01-01 00:00:00.000000')"
        )
    gate.run(0)
    with db.get_db(db_path) as conn:
        assert conn.execute("SELECT count(*) FROM credential_audit").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM config_change_requests").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM network_requests").fetchone()[0] == 0
        assert [r[0] for r in conn.execute("SELECT token_hash FROM secret_links")] == ["live"]


def test_the_daemon_installs_the_model_lists_before_any_worker_exists():
    """The boot refresh runs before the pool is created, so no task reads an
    empty discovered layer at a cold start (model-catalogue spec, Stage 4)."""
    from tests.support.drift import source_of

    body = source_of(sched.run_daemon)
    assert "boot_refresh(config)" in body
    assert body.index("boot_refresh(config)") < body.index("pool = WorkerPool(config)")


class TestCredentialMaintenance:
    """#1351: one clean-up that failed stopped every one after it."""

    CLEAN_UPS = (
        "istota.credentials.store.prune_history",
        "istota.credentials.audit.prune",
        "istota.config_editor.requests.prune",
        "istota.rooms.network_requests.prune",
        "istota.webui.auth.prune_step_ups",
        "istota.webui.auth.prune_ended_sessions",
        "istota.webui.mobile_auth.prune_requests",
        "istota.webui.secret_links.prune",
    )

    @pytest.mark.parametrize("failing", CLEAN_UPS)
    def test_a_failed_clean_up_stops_no_other(self, db_path, monkeypatch, caplog, failing):
        ran = []

        def stub(name):
            def run(*_args, **_kwargs):
                ran.append(name)
                if name == failing:
                    raise ValueError("boom")
            return run

        for name in self.CLEAN_UPS:
            monkeypatch.setattr(name, stub(name))
        gate = _by_name(Config(db_path=db_path))["credential-maintenance"]
        with caplog.at_level(logging.ERROR):
            gate.run(0.0)

        assert ran == list(self.CLEAN_UPS)
        assert caplog.text.count("Credential maintenance") == 1
        assert "boom" in caplog.text

    @pytest.mark.parametrize("value", [0, -1])
    def test_a_retention_under_one_day_keeps_the_default(self, tmp_path, value):
        path = tmp_path / "config.toml"
        path.write_text(
            f"[security]\ncredential_history_days = {value}\ncredential_audit_days = {value}\n",
        )
        security = load_config(path).security
        assert (security.credential_history_days, security.credential_audit_days) == (180, 365)
