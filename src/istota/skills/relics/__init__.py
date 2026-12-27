"""`istota-skill relics`: the agent's verbs on its user's relics (`istota.relics`).

Runs host-side through the skill proxy, with the daemon's view of the
filesystem. `save` is the only way a relic gets into the store.

Every verb but `starter`, which prints a file of the package, refuses unless the
calling task is its user's own: their turn, or
their own scheduled job. That is read from the task's row and from what the
proxy withholds, never from the command line, and a task that cannot be read is
refused. A guest's and a correspondent's turn, a task nobody asked in a shared
room and an incognito room get ``not_allowed_here``, and so does a text message
unless the user added `relics` to what those may reach. `link` then also asks
what every link of this kind asks (`webui.secret_links.turn_refusal`), so a
scheduled job sends none, and its answer never holds the link. `share` asks the
same and shares nothing: it sends the user a link to the page where they decide.
`--with` names whom that page would add, and `unshare --with` takes somebody out,
which needs nobody's approval.
`list` gives the address of a shared relic on those same turns alone, from what
`setup_env` read when the task began: the key that opens a share's token is in no
skill's environment.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, NoReturn

from istota import db
from istota.confirmations import flatten
from istota.lib.visible_text import visible_line
from istota.relics import audience, check, document, sharing, store
from istota.sandbox.host_paths import open_resolved, user_workspace_root
from istota.skills._cli import error_envelope, parse_and_resolve, run_skill_cli
from istota.skills._hostpath import EGRESS, host_path
from istota.skills._turn_access import calling_task_id, calling_task_incognito, calling_turn_passes
from istota.skills.skills import _guard_skill, _load_context
from istota.webui import secret_links

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger("istota.skills.relics")

#: The tokens of the user's shares, as JSON by share id. The proxy gives it to this program alone.
_TOKENS_VAR = "RELICS_SHARE_TOKENS"

_MESSAGES = {
    "bad_name": "--name takes lowercase letters, digits, - and _ (at most 64), and --title may not be empty",
    "not_utf8": "the file is not UTF-8 text",
    "not_html": "the file is not an HTML page",
    "too_large": f"the file is over {store.MAX_FILE_BYTES // (1024 * 1024)} MB",
    "will_not_load": (
        "a relic can load nothing from outside itself, and may not use WebRTC, WebTransport or "
        "connection hints. Put what is listed inline, or take it out, and save again"
    ),
    "too_complex": (
        "the page took too long to check, so nothing was saved. Look for markup that is not "
        "closed or repeats without end, make the page simpler and save again"
    ),
    "check_failed": "the page could not be checked, so nothing was saved",
}


_NO_SUCH_NAME = "the user has no relic of that name; `relics list` has the names"


def setup_env(ctx) -> dict[str, str]:
    """The user's share tokens, for a turn that may be told a shared relic's address."""
    config, task = ctx.config, ctx.task
    settings = getattr(config, "relics", None)
    if settings is None or not settings.enabled or type(getattr(task, "id", None)) is not int:
        return {}
    # Opening a database that is not there would make an empty one.
    if not config.db_path or not os.path.exists(config.db_path):
        return {}
    try:
        tokens = store.share_tokens(config.db_path, task.user_id)
        if not tokens or secret_links.turn_refusal(config, task.user_id, task.id) is not None:
            return {}
    except Exception as exc:
        logger.warning("task %s: the relics' share links could not be read: %s", task.id, type(exc).__name__)
        return {}
    return {_TOKENS_VAR: json.dumps(tokens)}


def _share_tokens() -> dict[str, str]:
    try:
        tokens = json.loads(os.environ.get(_TOKENS_VAR) or "{}")
    except ValueError:
        return {}
    return tokens if isinstance(tokens, dict) else {}


class Refusal(Exception):
    def __init__(self, reason: str, message: str = "", **extra: object) -> None:
        super().__init__(message or _MESSAGES[reason])
        self.reason = reason
        self.extra = extra


def _on_exception(exc: BaseException) -> dict:
    if isinstance(exc, Refusal):
        return error_envelope(str(exc), reason=exc.reason, **exc.extra)
    return error_envelope("the relics could not be read or changed", reason="internal_error",
                          type=type(exc).__name__)


def _caller() -> tuple[Config, str]:
    """The configuration and the user, once this task may use relics."""
    ctx = _load_context()
    config, user_id = ctx["config"], ctx["user_id"]
    if calling_task_incognito():
        raise Refusal("not_allowed_here", "relics cannot be used from an incognito room")
    if (
        not calling_turn_passes(user_id, config=config)
        or "relics" in ctx["withheld"]
        or (ctx["restricted"] and not ctx["weak"])
    ):
        raise Refusal("not_allowed_here", "relics can be used only on the user's own turn or in their "
                                          "own scheduled job, and not from this conversation")
    unavailable = _guard_skill("relics", ctx)
    if unavailable:
        raise Refusal("not_available", unavailable)
    return config, user_id


def _address(config: Config, relic: store.Relic) -> str:
    from istota.webui.origin import web_ui_url

    return f"{web_ui_url(config)}/relics/{relic.id}/"


def _named(config: Config, user_id: str, name: str) -> store.Relic | None:
    return next((relic for relic in store.list_for_user(config.db_path, user_id) if relic.slug == name), None)


def _read_page(path: str) -> bytes:
    """The file at ``path``, which `parse_and_resolve` checked, following no link that appeared since."""
    try:
        fd = open_resolved(path)
    except OSError as exc:
        raise Refusal("not_a_file", f"the file could not be opened: {exc.strerror or exc}") from None
    with os.fdopen(fd, "rb") as handle:
        content = handle.read(store.MAX_FILE_BYTES + 1)
    if len(content) > store.MAX_FILE_BYTES:
        raise Refusal("too_large")
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise Refusal("not_utf8") from None
    if not document.is_html(text):
        raise Refusal("not_html")
    return content


def _source_path(path: str) -> str:
    """``path`` below the user's folder, or as it is for a file in the task's own directory."""
    own = user_workspace_root()
    return os.path.relpath(path, own) if own is not None and path.startswith(f"{own}{os.sep}") else path


def _refuse(reason: str, limit: int) -> NoReturn:
    if reason == "too_many":
        raise Refusal(reason, f"the user already has {limit} relics, the most this server allows; one has to "
                              "be removed first") from None
    raise Refusal(reason) from None


def cmd_starter(args: argparse.Namespace) -> None:
    """The page itself and no envelope, for the task to redirect into a file."""
    sys.stdout.write(document.STARTER.read_text(encoding="utf-8"))


def cmd_save(args: argparse.Namespace) -> dict:
    config, user_id = _caller()
    content = _read_page(args.file)
    try:
        unloadable = check.unloadable(content)
    except check.CheckError as exc:
        raise Refusal(exc.reason) from None
    if unloadable.found:
        more = {"more": unloadable.more} if unloadable.more else {}
        raise Refusal("will_not_load", found=list(unloadable.found), **more)
    replaced = _named(config, user_id, args.name) is not None
    limit = config.relics.max_per_user
    try:
        relic = store.save(
            config.db_path, user_id, slug=args.name, title=args.title,
            source_path=_source_path(args.file), content=content, max_per_user=limit,
        )
    except store.RelicError as exc:
        _refuse(exc.reason, limit)
    return {"status": "ok", "name": relic.slug, "title": relic.title, "replaced": replaced,
            "address": _address(config, relic)}


#: Why an entry of a share lets nobody in.
_NO_ACCESS = {"archived": "the group is archived", "left": "the user is no longer in the group",
              "disabled": "the account is switched off"}


def _audience(config: Config, share: store.Share) -> dict:
    with db.get_db(config.db_path) as conn:
        names = audience.names(conn, config, share.user_id, share.readers)
        states = [audience.state(conn, config, share.user_id, reader) for reader in share.readers]
    shut = [f"{name}: {_NO_ACCESS[state]}" for name, state in zip(names, states, strict=True) if state != "ok"]
    return {
        "with": [name for name, state in zip(names, states, strict=True) if state == "ok"],
        **({"no_access": shut} if shut else {}),
        "entries": "together" if share.together else "kept apart",
    }


def _shared(config: Config, relic: store.Relic, *, with_address: bool) -> dict | None:
    share = store.share_of(config.db_path, relic.user_id, relic.id)
    if share is None:
        return None
    said = {"versions": "this and later" if share.follows else "one", "until": share.expires_at or "it is stopped",
            "public_link": share.by_link}
    if share.readers:
        said.update(_audience(config, share))
    if share.missing or (not share.follows and share.digest != relic.digest):
        # Without a name, `share` proposes a public link, which this share has not got.
        offer = "`relics share`" if share.by_link else "`relics share` with `--with` and one of those who have it"
        said["note"] = ("the shared copy is gone and opens for nobody" if share.missing
                        else "the shared version is older than the saved one") + f"; {offer} offers the new one"
    if not with_address or not share.by_link:
        return said
    token = _share_tokens().get(share.id)
    # A link turned off and on since the task began has another token.
    opened = store.share_for_token(config.db_path, token) if token else None
    if opened is None or opened.id != share.id:
        token = None
    address = sharing.address(config, token) if token else None
    if address:
        return {**said, "address": address}
    return {**said, "address_missing": "it cannot be read in this turn; it can from the user's next message on, "
                                       "if they shared the relic just now"}


def cmd_list(args: argparse.Namespace) -> dict:
    config, user_id = _caller()
    task_id = calling_task_id()
    # The address opens for anybody, so a scheduled job is not given it.
    own_turn = task_id is not None and secret_links.turn_refusal(config, user_id, task_id) is None
    listed = []
    for relic in store.list_for_user(config.db_path, user_id):
        entry = {"name": relic.slug, "title": relic.title, "saved": relic.updated_at,
                 "address": _address(config, relic)}
        if relic.missing:
            entry["save_again_from"] = relic.source_path
        shared = _shared(config, relic, with_address=own_turn)
        if shared:
            entry["shared"] = shared
        listed.append(entry)
    return {"status": "ok", "relics": listed}


#: Links of one kind to one relic a task may send, each for another version of it or other people.
_MAX_LINKS_PER_TASK = 3


def _asked_for(params: dict) -> tuple:
    """What a link of one kind to one relic is for: the version, and whom it names."""
    readers = params.get("readers")
    return params.get("digest"), None if readers is None else frozenset(map(tuple, readers))


def _once_per_task(task_id: int, intent: str, params: dict):
    """The ``check`` for `issue_and_queue`: a task sends one link of a kind to one relic, used or not.

    A link to share is for one version and one choice of people, so a page saved
    again since, or other names, may have another.
    """
    def check(conn) -> None:
        sent = [_asked_for(json.loads(row[0])) for row in conn.execute(
            "SELECT params FROM secret_links WHERE task_id = ? AND intent = ? "
            "AND json_extract(params, '$.relic_id') = ?", (task_id, intent, params["relic_id"]),
        ).fetchall()]
        if _asked_for(params) in sent:
            raise secret_links.LinkRefused(
                "link_already_sent", "a link was already sent for this request; the user should use that one")
        if len(sent) >= _MAX_LINKS_PER_TASK:
            raise secret_links.LinkRefused(
                "too_many_links", "this request sent several links already; the user can ask for a new one")

    return check


def _own_turn(config: Config, user_id: str) -> int:
    """The calling task's id, once it may have a link sent."""
    task_id = calling_task_id()
    if task_id is None:
        raise Refusal("not_allowed_here", "only the user's own turn can ask for a link")
    refused = secret_links.turn_refusal(config, user_id, task_id) or secret_links.origin_refusal(config)
    if refused:
        raise Refusal(refused.reason, refused.message)
    return task_id


def _send_link(config: Config, relic: store.Relic, task_id: int, intent: str, template: str, **extra: object) -> dict:
    # The agent chose the title, and the message is the host's.
    title = visible_line(flatten(relic.title))
    params = {"relic_id": relic.id, **extra}

    def compose(address: str, expires: str, r) -> str:
        return r(template, title=title, address=address, expires=expires)

    try:
        link, delivered_to = secret_links.issue_and_queue(
            config, user_id=relic.user_id, task_id=task_id, intent=intent, params=params,
            compose=compose, check=_once_per_task(task_id, intent, params))
    except secret_links.LinkRefused as exc:
        raise Refusal(exc.reason, exc.message) from None
    return {"status": "ok", "name": relic.slug, "expires_at": secret_links.iso_expiry(link),
            "delivered_to": delivered_to}


def cmd_link(args: argparse.Namespace) -> dict:
    config, user_id = _caller()
    relic = _named(config, user_id, args.name)
    if relic is None:
        raise Refusal("not_found", _NO_SUCH_NAME)
    task_id = _own_turn(config, user_id)
    if len(store.list_devices(config.db_path, user_id, relic.id)) >= store.MAX_DEVICES:
        raise Refusal("too_many_devices", f"{store.MAX_DEVICES} devices can open this relic already, the most it "
                                          "may have; the user has to remove one in the web app, under Files > Relics")
    return _send_link(config, relic, task_id, "relic_device", "link.relic.device")


def cmd_share(args: argparse.Namespace) -> dict:
    """Shares nothing: the user gets a link to the page where they look at the relic and decide."""
    config, user_id = _caller()
    relic = _named(config, user_id, args.name)
    if relic is None:
        raise Refusal("not_found", _NO_SUCH_NAME)
    task_id = _own_turn(config, user_id)
    readers, names = _whom_to_add(config, relic, args.readers) if args.readers is not None else ((), [])
    digest = store.document_digest(config.db_path, relic.id)
    if digest is None:
        raise Refusal("file_missing", f"the relic's file is gone; save it again from {relic.source_path}")
    if not readers:
        return {**_send_link(config, relic, task_id, "relic_share", "link.relic.share", digest=digest),
                "shared": False, "next": "the user decides on the page behind the link; `relics list` has the "
                                         "address once they did"}
    sent = _send_link(config, relic, task_id, "relic_share", "link.relic.share", digest=digest,
                      readers=[[reader.kind, reader.name] for reader in readers])
    return {**sent, "with": names, "shared": False,
            "next": "the user decides on the page behind the link, and nobody was given access yet. This link "
                    "replaces one sent before for this relic, so it has to name everybody the user asked for"}


_UNKNOWN = "no other member and no group of the user's has this name; ask the user whom they mean"
_AMBIGUOUS = "more than one could be meant; ask the user which, then use its `with` from the candidates"
_NOT_NEEDED = "this is the user, who can open their own relics"


def _whom_to_add(config: Config, relic: store.Relic, asked: list[str]) -> tuple[tuple[store.Reader, ...], list[str]]:
    share = store.share_of(config.db_path, relic.user_id, relic.id)
    with db.get_db(config.db_path) as conn:
        try:
            readers = audience.resolve(conn, config, relic.user_id, asked)
        except audience.NotResolved as exc:
            raise _not_resolved(conn, config, relic.user_id, exc, _UNKNOWN) from None
        names = audience.names(conn, config, relic.user_id, readers)
    if len({*readers, *(share.readers if share else ())}) > store.MAX_READERS:
        raise Refusal("too_many_readers", f"a relic can be shared with {store.MAX_READERS} people and groups at most")
    return readers, names


def _not_resolved(conn, config: Config, user_id: str, exc: audience.NotResolved, unknown: str) -> Refusal:
    message = {"unknown_recipient": unknown, "ambiguous": _AMBIGUOUS, "not_needed": _NOT_NEEDED}[exc.reason]
    if exc.reason != "ambiguous":
        return Refusal(exc.reason, message, name=exc.name)
    names = audience.names(conn, config, user_id, exc.candidates)
    return Refusal(exc.reason, message, name=exc.name, candidates=[
        {"with": f"{reader.kind}:{reader.name}", "name": name}
        for reader, name in zip(exc.candidates, names, strict=True)])


def cmd_unshare(args: argparse.Namespace) -> dict:
    config, user_id = _caller()
    relic = _named(config, user_id, args.name)
    if relic is None:
        raise Refusal("not_found", _NO_SUCH_NAME)
    if args.readers is not None:
        return _take_out(config, relic, args.readers)
    if not store.unshare(config.db_path, user_id, relic.id):
        raise Refusal("not_shared", _NOT_SHARED)
    return {"status": "ok", "name": relic.slug, "shared": False}


_NOT_SHARED = "this relic is not shared"
_NOT_HELD = "the relic is not shared with anybody of this name; `relics list` has whom it is shared with"


def _take_out(config: Config, relic: store.Relic, asked: list[str]) -> dict:
    """Narrows the audience, so it needs no approval. One wrong name takes nobody out."""
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        share = store.share_of(config.db_path, relic.user_id, relic.id)
        if share is None:
            raise Refusal("not_shared", _NOT_SHARED)
        try:
            readers = audience.resolve_held(conn, config, share, asked)
        except audience.NotResolved as exc:
            raise _not_resolved(conn, config, relic.user_id, exc, _NOT_HELD) from None
        left = sharing.take_out(conn, config, share, readers)
        reached = audience.people(conn, config, replace(share, readers=left)) if left else set()
        still = [reader for reader in readers if reader.kind == "user" and reader.name in reached]
        names = partial(audience.names, conn, config, relic.user_id)
        answer = {"status": "ok", "name": relic.slug, "shared": bool(left) or share.by_link,
                  "removed": names(readers), "with": names(left), "public_link": share.by_link}
        if still:
            answer["still_in_a_group"] = names(still)
    store.drop_old_copies(config.db_path, relic.id)
    return answer


def cmd_remove(args: argparse.Namespace) -> dict:
    config, user_id = _caller()
    relic = _named(config, user_id, args.name)
    if relic is None or not store.remove(config.db_path, user_id, relic.id):
        raise Refusal("not_found", _NO_SUCH_NAME)
    return {"status": "ok", "removed": relic.slug}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="istota-skill relics", description="Pages made for the user")
    verbs = parser.add_subparsers(dest="command", required=True)
    save = verbs.add_parser("save", help="Save an HTML file as a relic, or replace the one of that name")
    host_path(save, "file", mode=EGRESS, help="The HTML file, in the user's folder")
    save.add_argument("--name", required=True, help="Short name; the same name again replaces the page")
    save.add_argument("--title", required=True, help="What the user sees as its title")
    verbs.add_parser("starter", help="Print a page to start from: `relics starter > page.html`")
    verbs.add_parser("list", help="The user's relics, the last saved first")
    link = verbs.add_parser("link", help="Send the user a one-use link that opens a relic without signing in")
    link.add_argument("name")
    share = verbs.add_parser("share", help="Send the user a one-use link to the page where they can share a relic")
    share.add_argument("name")
    share.add_argument("--with", dest="readers", action="append", metavar="WHO",
                       help="A person or group to share it with, by name or id; repeat it for more. "
                            "Without it, the page offers a public link")
    unshare = verbs.add_parser("unshare", help="Stop sharing a relic; its public link never works again")
    unshare.add_argument("name")
    unshare.add_argument("--with", dest="readers", action="append", metavar="WHO",
                         help="Only take this person or group out; repeat it for more")
    remove = verbs.add_parser("remove", help="Delete a relic and what was saved in it")
    remove.add_argument("name")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = parse_and_resolve(build_parser(), argv)
    verbs = {"starter": cmd_starter, "save": cmd_save, "list": cmd_list, "link": cmd_link, "share": cmd_share,
             "unshare": cmd_unshare, "remove": cmd_remove}
    run_skill_cli(verbs, args, on_exception=_on_exception)
