"""Feeds skill — in-process facade for the native feeds CLI.

Resolves the user's :class:`FeedsContext` via
:func:`istota.feeds.resolve_for_user` and invokes
:mod:`istota.feeds.cli` through Click's ``CliRunner``. No subprocess,
no HTTP. Mirrors :mod:`istota.skills.money`.
"""

import argparse
import json
import os
import sys
from pathlib import Path

from istota.lib.egress_log import EGRESS_LIMITED_REASON, egress_limited, limited_refusal
from istota.lib.untrusted import frame_fields, frame_sentences
from istota.sandbox.host_paths import stage_resolved, write_resolved
from istota.skills._cli import (
    emit,
    fail,
    invoke_click,
    parse_and_resolve,
    run_skill_cli,
    unwrap_inner_error,
)
from istota.skills._hostpath import READ, WRITE, host_path


def _run(args: list[str], *, gmail=None, mail_accounts=None) -> dict:
    """Resolve the user's FeedsContext, invoke feeds.cli.cli, return parsed JSON.

    ``gmail`` and ``mail_accounts`` are what the daemon gave this process to read
    mail with, for ``run-scheduled`` alone.
    """
    from istota.config import load_config
    from istota.feeds import UserNotFoundError, ensure_initialised, resolve_for_user
    from istota.feeds.cli import cli

    user_id = os.environ.get("FEEDS_USER", "") or ""
    if not user_id:
        return {"status": "error", "error": "FEEDS_USER not set"}

    istota_cfg = load_config()
    try:
        feeds_ctx = resolve_for_user(user_id, istota_cfg)
    except UserNotFoundError as e:
        return {"status": "error", "error": str(e)}

    ensure_initialised(feeds_ctx)
    feeds_ctx.gmail = gmail
    feeds_ctx.mail_accounts = mail_accounts
    feeds_ctx.config = istota_cfg

    result = invoke_click(cli, ["-u", user_id, *args], feeds_ctx)

    if result.exception is not None and not isinstance(result.exception, SystemExit):
        return {
            "status": "error",
            "error": f"{type(result.exception).__name__}: {result.exception}",
        }
    if result.exit_code not in (0, None):
        raw = (result.stdout or f"exit {result.exit_code}").strip()
        return {"status": "error", **_reason(raw), "error": unwrap_inner_error(raw)}

    output = (result.stdout or "").strip()
    if not output:
        return {"status": "error", "error": "no output from feeds CLI"}
    try:
        return json.loads(output)
    except json.JSONDecodeError:
        return {"status": "error", "error": "the feeds CLI did not answer in JSON"}


def _reason(raw: str) -> dict:
    """The ``reason`` of a refusal that has one."""
    try:
        reason = json.loads(raw).get("reason")
    except (ValueError, AttributeError):
        return {}
    return {"reason": reason} if reason else {}


LABEL = "FEED CONTENT"

_WRITTEN_BY_A_FEED = {
    "feeds": ("title",),
    "entries": ("title", "author"),
    "mail_feeds": ("title",),
    "removed_mail_feeds": ("title",),
}


def _mark(data):
    """The answer with what a feed or a mail wrote marked as somebody else's text."""
    if not isinstance(data, dict):
        return data
    data = frame_fields(data, ("raw",), LABEL)
    for name, keys in _WRITTEN_BY_A_FEED.items():
        if isinstance(data.get(name), list):
            data[name] = [_mark_row(row, keys) for row in data[name]]
    return data


def _mark_row(row, keys):
    if not isinstance(row, dict):
        return row
    return frame_sentences(frame_fields(row, keys, LABEL), ("guid", "identity"), LABEL)


def _output(data) -> None:
    emit(_mark(data))


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def cmd_list(args):
    _output(_run(["list"]))


def cmd_categories(args):
    _output(_run(["categories"]))


def cmd_entries(args):
    cli_args = ["entries"]
    if args.status:
        cli_args += ["--status", args.status]
    if args.feed_id:
        cli_args += ["--feed-id", str(args.feed_id)]
    if args.category_id:
        cli_args += ["--category-id", str(args.category_id)]
    if args.category:
        cli_args += ["--category", args.category]
    if args.limit is not None:
        cli_args += ["--limit", str(args.limit)]
    if args.offset is not None:
        cli_args += ["--offset", str(args.offset)]
    if args.before is not None:
        cli_args += ["--before", str(args.before)]
    if args.after_value is not None:
        cli_args += ["--after-value", args.after_value]
    if args.after_id is not None:
        cli_args += ["--after-id", str(args.after_id)]
    if args.order:
        cli_args += ["--order", args.order]
    if args.direction:
        cli_args += ["--direction", args.direction]
    _output(_run(cli_args))


def cmd_add(args):
    cli_args = ["add", "--url", args.url]
    if args.title:
        cli_args += ["--title", args.title]
    if args.category:
        cli_args += ["--category", args.category]
    if args.poll_interval_minutes is not None:
        cli_args += ["--poll-interval-minutes", str(args.poll_interval_minutes)]
    if args.group_by:
        cli_args += ["--group-by", args.group_by]
    _output(_run(cli_args))


def cmd_remove(args):
    cli_args = ["remove"]
    if args.url:
        cli_args += ["--url", args.url]
    if args.id is not None:
        cli_args += ["--id", str(args.id)]
    _output(_run(cli_args))


def cmd_mail_feeds(args):
    cli_args = ["mail-feeds", args.action]
    if args.action != "list":
        cli_args += ["--id", str(args.id)]
    if args.action == "merge":
        cli_args += ["--into", str(args.into)]
    if args.action == "split":
        cli_args += ["--match-text", args.match_text, "--title", args.title]
    _output(_run(cli_args))


def cmd_refresh(args):
    cli_args = ["refresh"]
    if args.id is not None:
        cli_args += ["--id", str(args.id)]
    _output(_run(cli_args))


def cmd_poll(args):
    cli_args = ["poll"]
    if args.limit is not None:
        cli_args += ["--limit", str(args.limit)]
    _output(_run(cli_args))


def cmd_run_scheduled(args):
    cli_args = ["run-scheduled"]
    if args.limit is not None:
        cli_args += ["--limit", str(args.limit)]
    _output(_run(cli_args, gmail=args.gmail, mail_accounts=args.mail_accounts))


def cmd_prune(args):
    cli_args = ["prune"]
    if args.dry_run:
        cli_args += ["--dry-run"]
    _output(_run(cli_args))


def cmd_import_opml(args):
    with stage_resolved(args.path) as source:
        _output(_run(["import-opml", str(source)]))


def cmd_export_opml(args):
    result = _run(["export-opml", "--json"])
    if args.output and result.get("status") == "ok":
        text = result.pop("raw")
        write_resolved(Path(args.output), text.encode("utf-8"))
        result.update(path=args.output, bytes=len(text))
    _output(result)


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m istota.skills.feeds",
        description="Native feeds (RSS / Atom / Tumblr / Are.na / mail)",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("list", help="List subscribed feeds, and the mail that is read as feeds")
    sub.add_parser("categories", help="List categories")

    p_ent = sub.add_parser("entries", help="List entries")
    p_ent.add_argument("--status", choices=["unread", "read", "removed"])
    p_ent.add_argument("--feed-id", type=int)
    p_ent.add_argument("--category-id", type=int)
    p_ent.add_argument("--category", help="Category slug")
    p_ent.add_argument("--limit", type=int)
    p_ent.add_argument("--offset", type=int)
    p_ent.add_argument("--before", type=int, help="Unix ts; only entries published before this")
    p_ent.add_argument("--after-value", help="Page from this entry: its published_at, or fetched_at for --order created_at")
    p_ent.add_argument("--after-id", type=int, help="Page from this entry: its id (with --after-value)")
    p_ent.add_argument("--order", choices=["published_at", "created_at", "id"])
    p_ent.add_argument("--direction", choices=["asc", "desc"])

    p_add = sub.add_parser("add", help="Subscribe to a feed, or have mail read as feeds")
    p_add.add_argument("--url", required=True, help=(
        "Feed URL, tumblr:NAME, arena:SLUG, gmail:LABEL, alias:NAME (makes a mail address) "
        "or imap:ACCOUNT/FOLDER"
    ))
    p_add.add_argument("--title", help="Not for mail")
    p_add.add_argument("--category")
    p_add.add_argument("--poll-interval-minutes", type=int, help="Not for an address")
    p_add.add_argument(
        "--group-by", choices=["sender", "label"],
        help="For mail: a feed for each sender (default), or one for all of it (label)",
    )

    p_rm = sub.add_parser("remove", help="Unsubscribe from a feed or a mail feed, or stop reading mail as feeds")
    p_rm.add_argument("--url", help=(
        "gmail:LABEL, alias:NAME and imap:ACCOUNT/FOLDER go with all their feeds, and an "
        "address takes no more mail"
    ))
    p_rm.add_argument("--id", type=int, help="Feed id")

    p_news = sub.add_parser("mail-feeds", help="The feeds made from mail")
    news = p_news.add_subparsers(dest="action", required=True)
    news.add_parser("list", help="List mail feeds, removed ones too")
    p_restore = news.add_parser("restore", help="Bring a removed mail feed back, with an empty feed")
    p_merge = news.add_parser("merge", help="Move a mail feed and its posts into another")
    p_split = news.add_parser("split", help="Send later mail that contains a text to a feed of its own")
    for p in (p_restore, p_merge, p_split):
        p.add_argument("--id", type=int, required=True, help="Mail feed id, not a feed id")
    p_merge.add_argument("--into", type=int, required=True, help="Id of the mail feed that is kept")
    p_split.add_argument("--match-text", required=True, help="Text only the mail to split off contains")
    p_split.add_argument("--title", required=True, help="Title of the new feed")

    p_ref = sub.add_parser("refresh", help="Mark feeds as due for next poll")
    p_ref.add_argument("--id", type=int, help="Feed id; omit for all feeds")

    p_poll = sub.add_parser("poll", help="Poll all due feeds now")
    p_poll.add_argument("--limit", type=int)

    p_run = sub.add_parser("run-scheduled", help="Periodic poll entry point used by the scheduler")
    p_run.add_argument("--limit", type=int)

    p_prune = sub.add_parser(
        "prune", help="Apply the entry retention policy (run daily by the scheduler)",
    )
    p_prune.add_argument(
        "--dry-run", action="store_true",
        help="Report what would go; delete nothing",
    )

    p_imp = sub.add_parser("import-opml", help="Import an OPML file")
    host_path(
        p_imp, "path", mode=READ,
        help="Path to OPML file, inside your own workspace",
    )

    p_exp = sub.add_parser("export-opml", help="Export subscriptions as OPML")
    host_path(
        p_exp, "--output", "-o", mode=WRITE,
        help="Write to this file inside your own workspace instead of stdout",
    )

    return parser


def _take_gmail_access():
    """What the daemon gave this process for Gmail, out of the environment, so
    that nothing this process starts inherits it. None for every other run."""
    from istota.feeds.jobs import GMAIL_REFUSED_VAR, GMAIL_TOKEN_VAR
    from istota.feeds.models import GmailAccess

    token = os.environ.pop(GMAIL_TOKEN_VAR, None)
    refused = os.environ.pop(GMAIL_REFUSED_VAR, None)
    return GmailAccess(token=token, refused=refused) if token or refused else None


def _take_mail_accounts():
    """The same for what it signs in to mail accounts with."""
    from istota.feeds.jobs import MAIL_ACCOUNTS_VAR

    given = os.environ.pop(MAIL_ACCOUNTS_VAR, None)
    if given is None:
        return None
    from istota.feeds.account_access import read_sign_ins

    return read_sign_ins(given)


def main(argv=None):
    # Ahead of the parser: whatever the verb, and also when there is none.
    gmail = _take_gmail_access()
    mail_accounts = _take_mail_accounts()
    parser = build_parser()
    args = parse_and_resolve(parser, argv)
    args.gmail = gmail
    args.mail_accounts = mail_accounts

    if args.command in ("add", "import-opml") and egress_limited():
        fail(limited_refusal(f"feeds {args.command}"), reason=EGRESS_LIMITED_REASON)

    commands = {
        "list": cmd_list,
        "categories": cmd_categories,
        "entries": cmd_entries,
        "add": cmd_add,
        "remove": cmd_remove,
        "mail-feeds": cmd_mail_feeds,
        "refresh": cmd_refresh,
        "poll": cmd_poll,
        "run-scheduled": cmd_run_scheduled,
        "prune": cmd_prune,
        "import-opml": cmd_import_opml,
        "export-opml": cmd_export_opml,
    }
    if args.command not in commands:
        parser.print_help()
        sys.exit(1)

    # Every handler prints its own envelope and returns nothing, so the
    # epilogue's job here is the facade's rule that a raised exception comes
    # back as one JSON line and exit 1 rather than a traceback on stderr.
    run_skill_cli(commands, args, handlers_print=True)


if __name__ == "__main__":
    main()
