"""Memory search skill — search conversations and memory files.

CLI:
    python -m istota.skills.memory_search search "query" [--limit 10] [--source-type TYPE]
    python -m istota.skills.memory_search index conversation TASK_ID
    python -m istota.skills.memory_search index file PATH [--source-type TYPE]
    python -m istota.skills.memory_search reindex [--lookback-days 90]
    python -m istota.skills.memory_search stats

Env vars: ISTOTA_DB_PATH, ISTOTA_USER_ID, NEXTCLOUD_MOUNT_PATH
"""

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from istota.lib.date_parse import parse_loose_date, stored_utc_bound
from istota.sandbox import deferred
from istota.sandbox.host_paths import read_resolved_text
from istota.skills._cli import fail, parse_and_resolve, run_skill_cli
from istota.skills._hostpath import EGRESS, host_path
from istota.skills._turn_access import (
    INCOGNITO_HINT,
    INCOGNITO_REFUSAL,
    calling_task_id,
    calling_task_incognito,
)


def _get_conn() -> sqlite3.Connection:
    """Get DB connection from env var."""
    db_path = os.environ.get("ISTOTA_DB_PATH", "")
    if not db_path:
        print(json.dumps({"status": "error", "error": "ISTOTA_DB_PATH not set"}))
        sys.exit(1)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def _get_user_id() -> str:
    user_id = os.environ.get("ISTOTA_USER_ID", "")
    if not user_id:
        print(json.dumps({"status": "error", "error": "ISTOTA_USER_ID not set"}))
        sys.exit(1)
    return user_id


def _get_channel_user_ids() -> list[str] | None:
    """Build include_user_ids from ISTOTA_CONVERSATION_TOKEN env var."""
    token = os.environ.get("ISTOTA_CONVERSATION_TOKEN", "")
    if token:
        return [f"channel:{token}"]
    return None


def cmd_search(args) -> dict:
    """Search memory chunks.

    The `channel:` namespace holds the room's turns, whoever joined since. One
    from before the room was shared, or a job's, is found only by what its
    transcript shows (`db.drop_unshown_turns`). The room is
    `ISTOTA_CONVERSATION_TOKEN`, which the proxy sets from the task.
    """
    from istota import db
    from istota.memory.search import passage_day, search

    conn = _get_conn()
    user_id = _get_user_id()

    source_types = [args.source_type] if args.source_type else None
    include_user_ids = _get_channel_user_ids()
    since = getattr(args, "since", None)
    if not isinstance(since, str):
        since = None
    if since:
        since = stored_utc_bound(since)
        if since is None:
            return _since_error(args.since)
    topics = [args.topic] if getattr(args, "topic", None) else None
    entities_arg = getattr(args, "entity", None)
    entities = [entities_arg] if entities_arg else None
    results = search(conn, user_id, args.query, limit=args.limit, source_types=source_types,
                     include_user_ids=include_user_ids, since=since, topics=topics, entities=entities)
    results = db.drop_unshown_turns(
        conn, os.environ.get("ISTOTA_CONVERSATION_TOKEN", ""), results, viewer=user_id,
    )
    conn.close()

    return {
        "status": "ok",
        "query": args.query,
        "count": len(results),
        "results": [
            {
                "chunk_id": r.chunk_id,
                "content": r.content,
                "date": passage_day(r),
                "score": round(r.score, 6),
                "source_type": r.source_type,
                "source_id": r.source_id,
                "bm25_rank": r.bm25_rank,
                "vec_rank": r.vec_rank,
            }
            for r in results
        ],
    }


def cmd_index_conversation(args) -> dict:
    """Index a specific conversation by task ID."""
    from istota.db import answered_by_model, get_task
    from istota.memory.search import index_conversation, turn_answer
    from istota.rooms.scopes import in_job_mail_posture, turn_author

    conn = _get_conn()
    user_id = _get_user_id()

    row = conn.execute(
        "SELECT prompt, result FROM tasks WHERE id = ? AND user_id = ?",
        (args.task_id, user_id),
    ).fetchone()

    if not row:
        conn.close()
        return {"status": "error", "error": f"Task {args.task_id} not found for user {user_id}"}

    if get_task(conn, args.task_id).incognito:
        conn.close()
        return {
            "status": "error",
            "reason": INCOGNITO_REFUSAL,
            "error": f"Task {args.task_id} is in an incognito room, so it stays out of memory",
        }

    if not answered_by_model(get_task(conn, args.task_id)):
        conn.close()
        return {
            "status": "error",
            "reason": "program_output",
            "error": f"Task {args.task_id} ran a skill or a command, so its output stays out of memory",
        }

    # With no config the address fallback can only misread own mail as someone
    # else's, which refuses.
    task = get_task(conn, args.task_id)
    if turn_author(conn, task, own_addresses=None) != "own" or in_job_mail_posture(conn, task):
        conn.close()
        return {
            "status": "error",
            "reason": "not_owner_turn",
            "error": f"Task {args.task_id} answered somebody else's message, so it stays out of {user_id}'s memory",
        }

    n = index_conversation(
        conn, user_id, args.task_id, row[0] or "", turn_answer(conn, args.task_id, row[1]),
        created_at=task.completed_at)
    conn.close()

    return {"status": "ok", "task_id": args.task_id, "chunks_inserted": n}


def cmd_index_file(args) -> dict:
    """Index a file.

    The path is a *host* path and this CLI runs host-side, spawned by the skill
    proxy with the daemon's whole filesystem view — so an unbounded read here
    would let a task index the config file, another user's workspace or a
    session transcript and then retrieve the contents through `search`, walking
    past both the sandbox masks and the credential proxy. The scoping that
    makes the other subcommands safe is in their SQL; a filesystem argument
    needs its own.

    **`EGRESS`, which is a narrowing and is the point.** The bytes do not
    stay in this task: `search` hands them back afterwards, to this user and
    to whatever later task asks. So the roots are the ones nobody else writes
    into — the user's own workspace and this task's own deferred dir. What
    goes is the *shared* pair: the task's attachment copies, which the
    sandbox binds read-only because a task may read an attachment into its own reasoning (a
    different question from whether it may be indexed into a store), and
    `{mount}/Channels/{token}`. This verb used to
    resolve here against `_indexable_roots`, a second copy of the derivation
    that joined `ISTOTA_CONVERSATION_TOKEN` raw — a token of `../..` reached
    every user's directory. Stage 2 of ISSUE-447 put it on the shared rule
    with its root set preserved exactly; the stamp is what narrows it, so the
    narrowing has a test of its own rather than arriving inside a refactor.

    The path is resolved before dispatch, so nothing here connects on the way
    to saying no.
    """
    from istota.memory.search import index_file

    user_id = _get_user_id()
    # Stamped `EGRESS`: already resolved, already inside the workspace.
    # Resolution establishes existence, not regular-ness — `exists()` is true
    # of a directory and of a FIFO, and the workspace is bound read-write into
    # the sandbox, so `read_text()` on a model-made fifo would block a
    # host-side proxy worker for the whole skill-proxy timeout and on a
    # directory would return an errno string instead of this verb's message.
    resolved = Path(args.path)
    if not resolved.is_file():
        return {"status": "error", "error": f"Not a regular file: {resolved}"}

    content = read_resolved_text(resolved)
    source_type = args.source_type or "memory_file"
    conn = _get_conn()
    n = index_file(conn, user_id, str(resolved), content, source_type)
    conn.close()

    return {
        "status": "ok", "path": str(resolved), "source_type": source_type,
        "chunks_inserted": n,
    }


def cmd_reindex(args) -> dict:
    """Reindex all conversations and memory files.

    The config is the **real** one, not a `SimpleNamespace` carrying the mount
    alone. `reindex_all` reads `bot_dir_name` to reach `config/USER.md`, and
    `skills_dir` / `bundled_skills_dir` to know which per-skill overlays bind,
    so a stand-in built from one env var raised `AttributeError` before the
    first of those blocks ran — every `reindex` against a mounted deployment
    died there, reported as a traceback with no JSON envelope. This verb is a
    bulk reindex, so a TOML parse is not a cost worth avoiding; the rest of
    this CLI reads env vars because it runs per search.
    """
    from istota.config import load_config
    from istota.memory.search import reindex_all

    conn = _get_conn()
    user_id = _get_user_id()

    try:
        config = load_config()
    except Exception as e:  # noqa: BLE001 - the envelope contract is the point
        conn.close()
        return {"status": "error", "error": f"could not load config: {e}"}

    stats = reindex_all(conn, config, user_id, lookback_days=args.lookback_days)
    conn.close()

    if stats.get("files_skipped"):
        return {
            "status": "error",
            "error": f"memory files were not reindexed: {stats['files_skipped']}",
            **stats,
        }
    return {"status": "ok", **stats}


def cmd_stats(args) -> dict:
    """Get memory search stats."""
    from istota.memory.search import get_stats
    from istota.memory.knowledge_graph import ensure_table, get_fact_count

    conn = _get_conn()
    user_id = _get_user_id()

    include_user_ids = _get_channel_user_ids()
    stats = get_stats(conn, user_id, include_user_ids=include_user_ids)

    ensure_table(conn)
    fact_counts = get_fact_count(conn, user_id)
    stats["knowledge_facts"] = fact_counts

    # USER.md size — phase A observability for #3 (USER.md growth). Reported
    # in bytes so growth curves over time are easy to plot. None when the
    # file doesn't exist yet, which is distinct from 0 bytes.
    user_md_size = _user_md_size_bytes(user_id)
    stats["user_md_size_bytes"] = user_md_size

    conn.close()

    return {"status": "ok", **stats}


def _user_md_size_bytes(user_id: str) -> int | None:
    """Return USER.md size in bytes via the mount, or None if unavailable.

    Prefers ``ISTOTA_BOT_DIR_NAME`` when set. Otherwise falls back to a
    sole-candidate match — refuses to guess when multiple bot dirs exist
    (ISSUE-077: would otherwise silently report the wrong file's size).
    """
    mount = os.environ.get("NEXTCLOUD_MOUNT_PATH")
    if not mount:
        return None
    base = os.path.join(mount, "Users", user_id)
    bot = os.environ.get("ISTOTA_BOT_DIR_NAME", "")
    if bot:
        config_md = os.path.join(base, bot, "config", "USER.md")
        if os.path.isfile(config_md):
            try:
                return os.path.getsize(config_md)
            except OSError:
                return None
        return None
    if not os.path.isdir(base):
        return None
    candidates = [
        d for d in sorted(os.listdir(base))
        if os.path.isfile(os.path.join(base, d, "config", "USER.md"))
    ]
    if len(candidates) != 1:
        return None
    config_md = os.path.join(base, candidates[0], "config", "USER.md")
    try:
        return os.path.getsize(config_md)
    except OSError:
        return None


def cmd_facts(args) -> dict:
    """Query knowledge graph facts."""
    from istota.memory.knowledge_graph import (
        confirmed_day, ensure_table, get_current_facts, get_facts_as_of,
    )

    conn = _get_conn()
    user_id = _get_user_id()
    ensure_table(conn)

    if args.as_of:
        facts = get_facts_as_of(conn, user_id, args.as_of, subject=args.subject)
    else:
        facts = get_current_facts(conn, user_id, subject=args.subject,
                                   predicate=args.predicate)
    conn.close()

    return {
        "status": "ok",
        "count": len(facts),
        "facts": [
            {
                "id": f.id,
                "subject": f.subject,
                "predicate": f.predicate,
                "object": f.object,
                "valid_from": f.valid_from,
                "valid_until": f.valid_until,
                "confirmed": confirmed_day(f),
                "temporary": f.temporary,
                "source_type": f.source_type,
                "source_task_id": f.source_task_id,
            }
            for f in facts
        ],
    }


def cmd_timeline(args) -> dict:
    """Get entity timeline."""
    from istota.memory.knowledge_graph import (
        confirmed_day, ensure_table, get_entity_timeline,
    )

    conn = _get_conn()
    user_id = _get_user_id()
    ensure_table(conn)

    facts = get_entity_timeline(conn, user_id, args.subject)
    conn.close()

    return {
        "status": "ok",
        "subject": args.subject,
        "count": len(facts),
        "facts": [
            {
                "id": f.id,
                "predicate": f.predicate,
                "object": f.object,
                "valid_from": f.valid_from,
                "valid_until": f.valid_until,
                "confirmed": confirmed_day(f),
                "temporary": f.temporary,
                "source_type": f.source_type,
            }
            for f in facts
        ],
    }


def _defer_kg_op(entry: dict) -> bool:
    """Append a deferred knowledge-graph op for the scheduler to process.

    Returns True when the op was queued (sandbox mode, where the DB is
    read-only). Caller falls back to a direct write if False.
    """
    deferred_dir = os.environ.get("ISTOTA_DEFERRED_DIR", "")
    task_id = os.environ.get("ISTOTA_TASK_ID", "")
    if not deferred_dir or not task_id:
        return False

    from pathlib import Path

    path = Path(deferred_dir) / f"task_{task_id}_kg_ops.json"

    deferred.append_json(path, [entry])
    return True


def _defer_unchecked(entry: dict) -> bool:
    """Queue `entry` with no check, when this CLI has no DB to check against.

    That is the `skill_proxy_enabled = false` shape, where the CLI runs with
    the model's env and `ISTOTA_DB_PATH` is not in it. The replay still
    refuses an op that matches nothing, at WARNING.
    """
    if os.environ.get("ISTOTA_DB_PATH"):
        return False
    return _defer_kg_op(entry)


def _similar_fact_error(message: str, facts, hint: str) -> dict:
    from istota.memory.knowledge_graph import confirmed_day

    return {
        "status": "error",
        "reason": "similar_fact",
        "error": message,
        "matches": [
            {
                "id": f.id,
                "subject": f.subject,
                "predicate": f.predicate,
                "object": f.object,
                "valid_from": f.valid_from,
                "valid_until": f.valid_until,
                "confirmed": confirmed_day(f),
            }
            for f in facts
        ],
        "hint": hint,
    }


def _other_dates_error(conn, user_id: str, args, stored) -> dict:
    """The answer for a stored fact given with other dates.

    The write would only confirm it: a current fact is stored once, so
    `--keep-both` cannot add it again with the new dates.
    """
    from istota.memory.knowledge_graph import invalidation_refusal

    message = "This fact is stored with other dates. Nothing was written."
    if args.keep_both:
        message += " --keep-both cannot store the same fact twice."
    hints = []
    if (
        args.valid_until and args.valid_from in (None, stored.valid_from)
        and invalidation_refusal(conn, user_id, stored.id, args.valid_until) is None
    ):
        hints.append(f"To end it: invalidate {stored.id} --ended {args.valid_until}.")
    hints += [
        f"To correct its dates: --replaces {stored.id}, with --from and --until as they should be.",
        "If the stored dates are right: leave out --from and --until.",
        "For another occasion: say which one in the object.",
    ]
    return _similar_fact_error(message, [stored], " ".join(hints))


def cmd_add_fact(args) -> dict:
    """Store a fact. Deferred under sandbox; direct write otherwise.

    Asks before it queues, as `cmd_invalidate_fact` does. The write itself
    never declines a near match, so this is where the caller says whether the
    fact corrects the stored one or both are true. The same fact again is
    queued too: that confirms the stored one.
    """
    from istota.memory.knowledge_graph import (
        ensure_table, find_duplicate, gives_other_dates, later_values,
        replacement_refusal, similar_facts, write_fact,
    )

    if args.valid_from and args.valid_until and args.valid_until < args.valid_from:
        return {
            "status": "error",
            "error": f"The end {args.valid_until} is before the start {args.valid_from}. "
                     "Nothing was written.",
        }
    entry = {
        "op": "add_fact",
        "subject": args.subject,
        "predicate": args.predicate,
        "object": args.object,
        "valid_from": args.valid_from,
        "valid_until": args.valid_until,
        "replaces": args.replaces,
        "keep_both": args.keep_both,
        "source_type": "user_stated",
    }
    if _defer_unchecked(entry):
        return {"status": "ok", "deferred": True}

    conn = _get_conn()
    user_id = _get_user_id()
    fact = (args.subject, args.predicate, args.object)
    dates = {"valid_from": args.valid_from, "valid_until": args.valid_until}
    try:
        ensure_table(conn)
        refusal = replacement_refusal(conn, user_id, args.replaces, args.valid_from)
        if refusal is not None:
            return {"status": "error", "error": refusal}

        match = find_duplicate(conn, user_id, *fact, **dates, replaces=args.replaces)
        if match and gives_other_dates(match.fact, **dates):
            return _other_dates_error(conn, user_id, args, match.fact)
        if not (match or args.keep_both):
            later = later_values(conn, user_id, *fact, **dates, replaces=args.replaces)
            if later:
                ids = " ".join(f"--replaces {i}" for i in [*args.replaces, *(f.id for f in later)])
                return _similar_fact_error(
                    "Another value is stored that begins later, so this one would be "
                    "stored as over. Nothing was written.", later,
                    f"If the stored one is wrong: {ids}. If this one came before it: --keep-both.",
                )
        if not (match or args.replaces or args.keep_both):
            similar = similar_facts(conn, user_id, *fact, **dates)
            if similar:
                ids = " or ".join(f"--replaces {f.id}" for f in similar)
                return _similar_fact_error(
                    "A similar fact is stored. Nothing was written.", similar,
                    f"To correct it: {ids}. If both are true: --keep-both.",
                )

        if _defer_kg_op(entry):
            answer = {"deferred": True}
        else:
            write = write_fact(
                conn, user_id, *fact, **dates, replaces=args.replaces,
                source_task_id=calling_task_id(), source_type="user_stated",
            )
            conn.commit()
            if write.fact_id is None:
                return {"status": "error", "error": "The facts changed meanwhile. "
                                                    "Nothing was written."}
            answer = {"fact_id": write.fact_id}
    finally:
        conn.close()

    if match:
        answer = {"already_stored": match.fact.id}
        if args.replaces:
            answer["replaces"] = args.replaces
    return {"status": "ok", **answer}


def cmd_invalidate_fact(args) -> dict:
    """Invalidate a fact. Deferred under sandbox; direct write otherwise.

    Both paths ask `invalidation_refusal` first. Under the sandbox the write
    waits for the replay, after the model has answered, so a refusal found
    only there reached nobody (ISSUE-1080); this CLI runs host-side and can
    read the DB, so it refuses before it queues.
    """
    from istota.memory.knowledge_graph import (
        ensure_table, invalidate_fact, invalidation_refusal,
    )

    entry = {
        "op": "invalidate",
        "fact_id": args.fact_id,
        "ended": args.ended,
    }
    if _defer_unchecked(entry):
        return {"status": "ok", "deferred": True}

    conn = _get_conn()
    user_id = _get_user_id()
    try:
        ensure_table(conn)
        refusal = invalidation_refusal(conn, user_id, args.fact_id, args.ended)
        if refusal is not None:
            return {"status": "error", "error": refusal}

        if _defer_kg_op(entry):
            return {"status": "ok", "deferred": True}

        result = invalidate_fact(
            conn, user_id, args.fact_id, ended=args.ended,
            source_task_id=calling_task_id(),
        )
        conn.commit()
    finally:
        conn.close()

    if not result:
        return {"status": "error", "error": f"Fact {args.fact_id} not found or no longer current"}

    return {"status": "ok", "fact_id": args.fact_id}


def cmd_delete_fact(args) -> dict:
    """Hard delete a fact. Deferred under sandbox; direct write otherwise.

    Checked before queueing, as `cmd_invalidate_fact` is.
    """
    from istota.memory.knowledge_graph import (
        delete_fact, ensure_table, get_user_fact,
    )

    entry = {"op": "delete", "fact_id": args.fact_id}
    if _defer_unchecked(entry):
        return {"status": "ok", "deferred": True}

    conn = _get_conn()
    user_id = _get_user_id()
    ensure_table(conn)
    if get_user_fact(conn, user_id, args.fact_id) is None:
        conn.close()
        return {"status": "error", "error": f"Fact {args.fact_id} not found"}

    if _defer_kg_op(entry):
        conn.close()
        return {"status": "ok", "deferred": True}

    result = delete_fact(conn, user_id, args.fact_id, source_task_id=calling_task_id())
    conn.commit()
    conn.close()

    if not result:
        return {"status": "error", "error": f"Fact {args.fact_id} not found"}

    return {"status": "ok", "fact_id": args.fact_id}


def _since_error(value) -> dict:
    return {
        "status": "error",
        "error": f"--since {value!r} is not a UTC timestamp (YYYY-MM-DD[ HH:MM[:SS]])",
    }


def cmd_fact_history(args) -> dict:
    """Show audit history for knowledge graph mutations."""
    from istota.memory.knowledge_graph import ensure_table, get_fact_history

    since = None
    if args.since:
        since = stored_utc_bound(args.since)
        if since is None:
            return _since_error(args.since)
    user_id = os.environ.get("ISTOTA_USER_ID", "default")
    conn = _get_conn()
    ensure_table(conn)
    rows = get_fact_history(
        conn, user_id,
        entity=args.entity,
        since=since,
        limit=args.limit,
    )
    conn.close()
    return {
        "status": "ok",
        "user_id": user_id,
        "count": len(rows),
        "rows": [
            {
                "id": r.id,
                "fact_id": r.fact_id,
                "op": r.op,
                "ts": r.ts,
                "source_task_id": r.source_task_id,
                "source_type": r.source_type,
                "before": r.before_json,
                "after": r.after_json,
            }
            for r in rows
        ],
    }


def _iso_day(value: str) -> str:
    if parse_loose_date(value) != value:
        raise argparse.ArgumentTypeError(f"{value!r} is not a YYYY-MM-DD date")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m istota.skills.memory_search",
        description="Memory search skill",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # search command
    search_p = sub.add_parser("search", help="Search memory chunks")
    search_p.add_argument("query", help="Search query")
    search_p.add_argument("--limit", type=int, default=10, help="Max results (default: 10)")
    search_p.add_argument("--source-type", help="Filter by source type")
    search_p.add_argument("--since", help="Only results from this UTC date or time on (YYYY-MM-DD[ HH:MM[:SS]]); a dated memory counts for its whole day")
    search_p.add_argument("--topic", help="Filter by topic (work, tech, personal, finance, admin, learning, meta)")
    search_p.add_argument("--entity", help="Filter by entity name")

    # index command with subcommands
    index_p = sub.add_parser("index", help="Index content")
    index_sub = index_p.add_subparsers(dest="index_command", required=True)

    conv_p = index_sub.add_parser("conversation", help="Index a conversation by task ID")
    conv_p.add_argument("task_id", type=int, help="Task ID to index")

    file_p = index_sub.add_parser("file", help="Index a file")
    host_path(file_p, "path", mode=EGRESS, help="File in your own workspace")
    file_p.add_argument("--source-type", help="Source type (default: memory_file)")

    # reindex command
    reindex_p = sub.add_parser("reindex", help="Reindex all content")
    reindex_p.add_argument("--lookback-days", type=int, default=90, help="Days to look back (default: 90)")

    # stats command
    sub.add_parser("stats", help="Show memory search stats")

    # facts command (knowledge graph query)
    facts_p = sub.add_parser("facts", help="Query knowledge graph facts")
    facts_p.add_argument("--subject", help="Filter by entity subject")
    facts_p.add_argument("--predicate", help="Filter by predicate type")
    facts_p.add_argument("--as-of", help="Historical query at date (YYYY-MM-DD)")

    # timeline command
    timeline_p = sub.add_parser("timeline", help="Get entity timeline")
    timeline_p.add_argument("subject", help="Entity name")

    # add-fact command
    add_fact_p = sub.add_parser("add-fact", help="Manually add a fact")
    add_fact_p.add_argument("subject", help="Entity subject")
    add_fact_p.add_argument("predicate", help="Relationship predicate")
    add_fact_p.add_argument("object", help="Object value")
    add_fact_p.add_argument("--from", dest="valid_from", type=_iso_day,
                            help="Valid from date (YYYY-MM-DD)")
    add_fact_p.add_argument("--until", dest="valid_until", type=_iso_day,
                            help="Day it ends (YYYY-MM-DD)")
    add_fact_p.add_argument("--replaces", type=int, action="append", default=[], metavar="ID",
                            help="A stored fact this one corrects or follows, which ends (repeatable)")
    add_fact_p.add_argument("--keep-both", action="store_true",
                            help="Store it beside a similar fact")

    # invalidate command
    inv_p = sub.add_parser("invalidate", help="Mark a fact as ended")
    inv_p.add_argument("fact_id", type=int, help="Fact ID")
    inv_p.add_argument("--ended", help="End date (YYYY-MM-DD, default: today)")

    # delete-fact command
    del_p = sub.add_parser("delete-fact", help="Hard delete a fact")
    del_p.add_argument("fact_id", type=int, help="Fact ID")

    # fact-history command — audit log of KG mutations
    hist_p = sub.add_parser(
        "fact-history",
        help="Show audit history of knowledge graph mutations",
    )
    hist_p.add_argument(
        "--entity",
        help="Filter rows whose snapshot mentions this entity (subject or object)",
    )
    hist_p.add_argument("--since", help="UTC date or time (YYYY-MM-DD[ HH:MM[:SS]]); rows on or after it")
    hist_p.add_argument("--limit", type=int, default=50, help="Max rows (default: 50)")

    return parser


def main(argv=None):
    parser = build_parser()
    args = parse_and_resolve(parser, argv)

    if calling_task_incognito():
        fail(INCOGNITO_HINT, reason=INCOGNITO_REFUSAL)

    commands = {
        "search": cmd_search,
        "index": lambda a: cmd_index_conversation(a) if a.index_command == "conversation" else cmd_index_file(a),
        "reindex": cmd_reindex,
        "stats": cmd_stats,
        "facts": cmd_facts,
        "timeline": cmd_timeline,
        "add-fact": cmd_add_fact,
        "invalidate": cmd_invalidate_fact,
        "delete-fact": cmd_delete_fact,
        "fact-history": cmd_fact_history,
    }

    run_skill_cli(commands, args)


if __name__ == "__main__":
    main()
