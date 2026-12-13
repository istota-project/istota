"""The money classifier pass, handed from a commit to the daemon.

A commit books every row from rules alone (`intake.commit_batch`), and with
`[money] classifier` on it marks the rows no user rule classified
`model_state='pending'`. The caller then leaves a request here, in the
reserved `shared_kv` namespace `_money_classify`, and the daemon's
`money-classify-request` gate runs the pass on a background thread, at most
one run per user at a time. The web process carries no provider credentials
and makes no long call, so the model is called from the daemon, as health
extraction is (`health/extract_requests.py`, ISSUE-697).

The request is a wake-up, not a work list. A run drains the user's pending
rows, from any batch, up to `[money] classifier_max_rows`; rows left over wait
for the next tick, and the request stays until no pending row is left, so a
daemon restarted mid-run carries on where it stopped. Rows already done are
not sent again. The batch row is the answer the page reads: its
`model_state` and `counts_json["model"]`. `answered:` keys exist only so the
gate does not pick a request up twice, and `sweep_answered` removes them
after a day, from the money job's stale-batch sweep.

Keys are `request:<user_id>:<batch_id>`: batch ids count per user database,
so two users' first batches are both batch 1.

What a run sends is listed on `config.MoneyModuleConfig`. Nothing here logs a
description, payee, amount or account string; the model's raw reply is logged
at DEBUG only, cut to 2 KB.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from istota.money import classifier

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

NAMESPACE = "_money_classify"
_REQUEST_PREFIX = "request:"
_ANSWERED_PREFIX = "answered:"
GATE_PREFIX = "money-classify-request:"
SOURCE_TYPE = "money"
ORIGIN = "money_classifier"
LABEL = "Money transaction classifier"
#: Requests one user may hold. A further commit's rows still go into the next
#: run, since a run drains every pending row the user has.
MAX_PENDING_PER_USER = 3
CHUNK_ROWS = 40
ANSWER_RETENTION = timedelta(hours=24)
_POLL_BUSY_MS = 2000
_REPLY_LOG_CHARS = 2048
# shared_kv.updated_at is written by SQLite's datetime('now').
_KV_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


@dataclass
class RunResult:
    sent: int = 0
    updated: int = 0
    unsure: int = 0
    failed: int = 0
    remaining: int = 0
    booking_failed: dict[str, list[str]] = field(default_factory=dict)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _request_key(user_id: str, batch_id: int) -> str:
    return f"{_REQUEST_PREFIX}{user_id}:{batch_id}"


def _settings(config: "Config"):
    from istota.config import MoneyModuleConfig

    return getattr(config, "money", None) or MoneyModuleConfig()


def queue_classification(config: "Config", user_id: str, batch_id: int) -> str | None:
    """Ask the daemon to run the pass for `user_id`. Returns the request key,
    or None when the classifier is off or the user already has
    `MAX_PENDING_PER_USER` requests waiting (the batch's rows then go into
    one of those runs)."""
    from istota import db

    if not _settings(config).classifier:
        return None
    key = _request_key(user_id, batch_id)
    value = json.dumps({"user_id": user_id, "batch_id": batch_id, "at": _now()})
    with db.get_db(config.db_path) as conn:
        # One write transaction from the count, so two commits cannot both
        # take the last slot.
        conn.execute("BEGIN IMMEDIATE")
        held = _user_requests(conn, user_id)
        if key not in held and len(held) >= MAX_PENDING_PER_USER:
            return None
        db.shared_kv_set(conn, NAMESPACE, key, value, "money")
    return key


def _parse(value: str) -> dict | None:
    try:
        parsed = json.loads(value)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _user_requests(conn: sqlite3.Connection, user_id: str) -> dict[str, dict]:
    out = {}
    for row in conn.execute(
        "SELECT key, value FROM shared_kv WHERE namespace = ? AND key LIKE ?",
        (NAMESPACE, _REQUEST_PREFIX + "%"),
    ):
        request = _parse(row["value"])
        if request is not None and request.get("user_id") == user_id:
            out[row["key"]] = request
    return out


def pending_users(config: "Config") -> list[str]:
    """The users with a request waiting. One indexed read, for the dispatch loop.

    A value that names no user is removed rather than kept, so one bad row
    cannot stay in the queue.
    """
    if not Path(config.db_path).exists():
        return []
    from istota import db

    users: set[str] = set()
    bad: list[str] = []
    with db.get_db(config.db_path, busy_timeout_ms=_POLL_BUSY_MS) as conn:
        for row in conn.execute(
            "SELECT key, value FROM shared_kv WHERE namespace = ? AND key LIKE ?",
            (NAMESPACE, _REQUEST_PREFIX + "%"),
        ):
            request = _parse(row["value"])
            user_id = request.get("user_id") if request else None
            if isinstance(user_id, str) and user_id:
                users.add(user_id)
            else:
                bad.append(row["key"])
        for key in bad:
            logger.warning("money_classify_request_dropped key=%s", key)
            db.shared_kv_delete(conn, NAMESPACE, key)
    return sorted(users)


def poll_money_classify_requests(
    config: "Config", spawn: Callable[[str, Callable[[], object]], object],
) -> None:
    """The `money-classify-request` gate's body: one read, then one `spawn`
    per user with a request, named `money-classify-request:<user>`, so the
    scheduler's in-flight registry keeps one run per user. Never raises."""
    try:
        users = pending_users(config)
    except sqlite3.OperationalError as exc:
        logger.debug("money_classify_poll_skipped reason=%s", exc)
        return
    except Exception:  # noqa: BLE001 - a raise here takes the dispatch loop
        logger.warning("money_classify_poll_failed", exc_info=True)
        return
    for user_id in users:
        spawn(GATE_PREFIX + user_id, lambda user_id=user_id: answer_user(config, user_id))


def _record_answered(config: "Config", user_id: str) -> None:
    """Move every request `user_id` holds to `answered:`. Never raises."""
    from istota import db

    try:
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for key, request in _user_requests(conn, user_id).items():
                answered = _ANSWERED_PREFIX + key[len(_REQUEST_PREFIX):]
                db.shared_kv_set(
                    conn, NAMESPACE, answered,
                    json.dumps({**request, "answered_at": _now()}), "daemon",
                )
                db.shared_kv_delete(conn, NAMESPACE, key)
    except Exception as exc:  # noqa: BLE001 - the rows are done whatever this says
        logger.warning("money_classify_answer_unwritten user=%s err=%s", user_id, exc)


def sweep_answered(
    config: "Config", user_id: str, *, now: datetime | None = None,
    max_age: timedelta = ANSWER_RETENTION,
) -> int:
    """Delete `user_id`'s answered keys older than `max_age`. Returns how many."""
    from istota import db

    if not Path(config.db_path).exists():
        return 0
    cutoff = ((now or datetime.now(timezone.utc)) - max_age).strftime(_KV_TIME_FORMAT)
    swept = 0
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for row in conn.execute(
            "SELECT key, value FROM shared_kv WHERE namespace = ? AND key LIKE ?"
            " AND updated_at < ?",
            (NAMESPACE, _ANSWERED_PREFIX + "%", cutoff),
        ).fetchall():
            answered = _parse(row["value"])
            if answered is not None and answered.get("user_id") == user_id:
                db.shared_kv_delete(conn, NAMESPACE, row["key"])
                swept += 1
    return swept


# Rows of a batch being undone are not sent: the undo deletes them, and an
# undo cut short would otherwise keep the request open for good.
_PENDING_ROWS = (
    "FROM money_transactions WHERE model_state = 'pending' AND batch_id NOT IN"
    " (SELECT id FROM money_import_batches WHERE state = 'undoing')"
)


def _pending_count(conn: sqlite3.Connection) -> int:
    return conn.execute(f"SELECT COUNT(*) {_PENDING_ROWS}").fetchone()[0]


def refresh_batches(conn: sqlite3.Connection, *, running: bool = False) -> None:
    """Set each open batch's `model_state` and `counts_json["model"]` from its rows.

    An open batch is one whose state is `pending` or `running`. It stays
    `pending` while it has pending rows (`running` while a run holds them,
    with `running=True`), else `failed` when every row the pass ended on
    failed, else `done`.
    """
    for batch in conn.execute(
        "SELECT id, counts_json FROM money_import_batches"
        " WHERE model_state IN ('pending', 'running')"
    ).fetchall():
        tally = {"pending": 0, "done": 0, "failed": 0, "updated": 0}
        for row in conn.execute(
            "SELECT model_state, class_method FROM money_transactions WHERE batch_id = ?",
            (batch["id"],),
        ):
            if row["model_state"] in ("pending", "done", "failed"):
                tally[row["model_state"]] += 1
            if row["class_method"] == "model":
                tally["updated"] += 1
        if tally["pending"]:
            state = "running" if running else "pending"
        elif tally["failed"] and not tally["done"]:
            state = "failed"
        else:
            state = "done"
        counts = json.loads(batch["counts_json"] or "{}")
        counts["model"] = tally
        conn.execute(
            "UPDATE money_import_batches SET model_state = ?, counts_json = ? WHERE id = ?",
            (state, json.dumps(counts), batch["id"]),
        )


def _clear_pending(conn: sqlite3.Connection) -> None:
    """With the classifier switched off: the rows stay as rules booked them."""
    now = _now()
    conn.execute(
        "UPDATE money_transactions SET model_state = '', updated_at = ?"
        " WHERE model_state = 'pending'", (now,),
    )
    conn.execute(
        "UPDATE money_import_batches SET model_state = ''"
        " WHERE model_state IN ('pending', 'running')"
    )


def _narrow_completer(config: "Config", user_id: str) -> Callable[[str], str | None]:
    """One completer per call: a native provider closes after its call."""
    settings = _settings(config)

    def _call(prompt: str) -> str | None:
        from istota import executor

        completer = executor.build_narrow_completer(
            config, user_id=user_id, source_type=SOURCE_TYPE,
            model=settings.classifier_model,
            timeout=settings.classifier_timeout_seconds,
            origin=ORIGIN, label=LABEL,
        )
        return completer(prompt)

    return _call


def classify_pending(
    conn: sqlite3.Connection,
    completer: Callable[[str], str | None],
    *,
    max_rows: int,
    ledgers: list,
    routes: list[dict],
    accounts: list[dict],
    categories: dict,
    tags: list[dict],
    hint_rule_ids: frozenset[int] = frozenset(),
) -> RunResult:
    """One run over the pending rows in a user's `money.db`.

    Sends at most `max_rows` rows, `CHUNK_ROWS` to a call, applies each
    chunk's answers and makes the ledgers match the rows it changed. A call
    that fails or raises marks its rows failed; the run goes on with the next
    chunk and does not retry. Every config argument is loaded by the caller
    beforehand, as for `intake.commit_batch`.
    """
    from istota.money.core import intake

    result = RunResult()
    ids = [r[0] for r in conn.execute(
        f"SELECT id {_PENDING_ROWS} ORDER BY id LIMIT ?",
        (max(0, int(max_rows)),),
    )]
    if ids:
        with intake._write_txn(conn):
            refresh_batches(conn, running=True)
        open_categories = {cid: c for cid, c in categories.items() if not c.archived}
        open_tags = [t for t in tags if not t.get("archived")]
        for start in range(0, len(ids), CHUNK_ROWS):
            chunk = ids[start:start + CHUNK_ROWS]
            marks = ",".join("?" * len(chunk))
            rows = conn.execute(
                f"SELECT * FROM money_transactions WHERE id IN ({marks}) ORDER BY id", chunk,
            ).fetchall()
            examples = classifier.load_examples(
                conn, categories, rows=rows, hint_rule_ids=hint_rule_ids,
            )
            prompt_rows = classifier.prompt_rows(rows, accounts)
            prompt = classifier.build_prompt(prompt_rows, open_categories, open_tags, examples)
            try:
                reply = completer(prompt)
            except Exception as exc:  # noqa: BLE001 - a failed call fails its chunk
                logger.warning("money_classify_call_failed error=%s", type(exc).__name__)
                reply = None
            if reply is None:
                answers = {}
            else:
                logger.debug("money_classify_reply %s", reply[:_REPLY_LOG_CHARS])
                answers = classifier.parse_reply(reply, prompt_rows, open_categories, open_tags)
            applied = classifier.apply_answers(conn, answers, sent=[r.txn_id for r in prompt_rows])
            result.sent += len(prompt_rows)
            result.updated += applied.updated
            result.unsure += applied.unsure
            result.failed += applied.failed
            if applied.changed:
                booking = intake.sync_rows(
                    conn, applied.changed, ledgers=ledgers, routes=routes,
                    accounts=accounts, categories=categories,
                )
                for ledger, errors in booking.failed.items():
                    result.booking_failed.setdefault(ledger, []).extend(errors)
    with intake._write_txn(conn):
        refresh_batches(conn)
    result.remaining = _pending_count(conn)
    return result


def answer_user(
    config: "Config", user_id: str, *, completer: Callable[[str], str | None] | None = None,
) -> RunResult | None:
    """Run the pass for one user and answer their requests once nothing is
    left pending. Runs on the gate's background thread. Never raises."""
    from istota.money import config_store
    from istota.money._loader import UserNotFoundError, resolve_for_user
    from istota.money.db import get_db

    settings = _settings(config)
    try:
        try:
            ctx = resolve_for_user(user_id, config)
        except UserNotFoundError:
            # A removed user, or money switched off: nothing will ever run.
            logger.info("money_classify_user_gone user=%s", user_id)
            _record_answered(config, user_id)
            return None
        if not settings.classifier:
            with get_db(ctx.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                _clear_pending(conn)
            _record_answered(config, user_id)
            return None
        # The config store opens its own connections, so it is read before
        # this run holds any write transaction on the same file.
        routes = config_store.list_ledger_settings(ctx.db_path)
        accounts = config_store.list_import_accounts(ctx.db_path)
        categories = config_store.load_categories(ctx.db_path)
        tags = config_store.list_tags(ctx.db_path)
        hint_rule_ids = config_store.hint_rule_ids(ctx.db_path)
        with get_db(ctx.db_path) as conn:
            result = classify_pending(
                conn, completer or _narrow_completer(config, user_id),
                max_rows=settings.classifier_max_rows, ledgers=ctx.ledgers,
                routes=routes, accounts=accounts, categories=categories, tags=tags,
                hint_rule_ids=hint_rule_ids,
            )
    except Exception:  # noqa: BLE001 - a background run; the request stays for the next tick
        logger.error("money_classify_run_failed user=%s", user_id, exc_info=True)
        return None
    logger.info(
        "money_classify_run user=%s sent=%d updated=%d unsure=%d failed=%d remaining=%d",
        user_id, result.sent, result.updated, result.unsure, result.failed, result.remaining,
    )
    if result.remaining == 0:
        _record_answered(config, user_id)
    return result
