"""Default scheduled jobs for the money module.

When a user has the money module enabled, the istota scheduler auto-seeds
these jobs into the ``scheduled_jobs`` table. Names use the
``_module.money.`` prefix so they are not subject to CRON.md orphan
deletion — users cannot rename or remove them via CRON.md, only disable
them in the DB.

Phase 1.3 (unified credential resolution refactor): jobs are dispatched
as skill-tasks (``skill`` + ``skill_args``) rather than shell
command-tasks, so the master Fernet key no longer needs to flow into the
subprocess env. The skill module's ``setup_env`` and the env-first
loader resolve ``MONEY_USER`` and the Monarch credential triple.

Only ``run-scheduled`` is auto-seeded; it folds in an opportunistic
monarch sync (when configured), the exchange-rate sync and the invoice
schedule check. Users
who want narrated/observable monarch syncs add their own prompt-based
job to CRON.md.
"""

import json
from dataclasses import dataclass

MODULE_PREFIX = "_module.money."


@dataclass(frozen=True)
class ModuleJob:
    name: str
    cron: str
    skill: str
    skill_args: tuple[str, ...]


DEFAULT_JOBS: tuple[ModuleJob, ...] = (
    ModuleJob(
        name=f"{MODULE_PREFIX}run_scheduled",
        cron="0 8 * * *",
        skill="money",
        skill_args=("run-scheduled",),
    ),
)


def jobs_for_user(user_context, user_id: str, framework_db_path=None) -> list[dict]:
    """Render module job definitions for a specific user.

    Returns dicts with ``name``, ``cron``, ``skill``, ``skill_args``
    (JSON-encoded ``list[str]``). Skips ``run-scheduled`` entirely when
    neither monarch, invoicing, a non-USD import account nor a ledger holding
    a foreign currency is configured (nothing periodic to do). Monarch is
    configured by a legacy profile, or, for a user on the store, by a Monarch
    session in the framework DB's secrets. A non-USD import account and a
    ledger holding a currency other than its operating one need the daily
    exchange rates.
    """
    has_periodic_work = bool(
        user_context.monarch_config_path or user_context.invoicing_config_path
    )
    if not has_periodic_work and user_context.db_path:
        from istota.money.config_store import (
            has_foreign_import_account, has_invoicing_data, has_monarch_data,
        )
        has_periodic_work = (
            has_monarch_data(user_context.db_path)
            or has_invoicing_data(user_context.db_path)
            or has_foreign_import_account(user_context.db_path)
            or _store_sync_configured(user_context.db_path, user_id, framework_db_path)
        )
    if not has_periodic_work:
        has_periodic_work = _ledger_holds_foreign_currency(user_context)
    if not has_periodic_work:
        return []
    return [
        {
            "name": j.name,
            "cron": j.cron,
            "skill": j.skill,
            "skill_args": json.dumps(list(j.skill_args)),
        }
        for j in DEFAULT_JOBS
    ]


def _ledger_holds_foreign_currency(user_context) -> bool:
    """Whether a ledger holds an ISO currency other than its operating one.

    Checked last, since it loads each ledger, and only when `[money]
    fx_sources` names a source: with none the daily sync fetches nothing.
    """
    from pathlib import Path

    from istota.money.core.ledger import foreign_currencies

    if not getattr(user_context, "fx_sources", ()):
        return False
    for entry in user_context.ledgers or []:
        path = Path(entry["path"])
        if path.is_file() and foreign_currencies(path):
            return True
    return False


def _store_sync_configured(db_path, user_id: str, framework_db_path) -> bool:
    from istota.credentials.store import secret_exists
    from istota.money.config_store import monarch_intake_mode

    if framework_db_path is None or monarch_intake_mode(db_path) != "store":
        return False
    return secret_exists(framework_db_path, user_id, "monarch", "session_id")
