"""Bounded cross-process admission to the single-threaded browser API."""

from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

import httpx

from istota.config import BROWSER_API_TOKEN_VAR
from istota.lib.file_lock import exclusive_lock
from istota.outbound.client import (
    BLOCKED, UNCHECKED, USER_NAME_REFUSED, Outgoing, OutboundRefused, Verdict, process_client,
    refusal,
)

logger = logging.getLogger(__name__)

QUEUE_WAIT_TIMEOUT = 90.0


class BrowserQueueTimeout(TimeoutError):
    """The browser stayed busy; no HTTP request was sent."""


def _queue_timeout(_path):
    return BrowserQueueTimeout(
        "Browser busy: timed out waiting for admission; no page request was sent."
    )


class BrowserAdmissionUnconfigured(RuntimeError):
    """No framework database path names where the admission lock lives."""


def _admission_database(db_path) -> Path:
    """Where the framework database is, and so where the lock lives (#572).

    The daemon passes its config's path, and a skill CLI run through the proxy
    inherits it as ISTOTA_DB_PATH. With the proxy off the executor withholds
    that variable from the model's environment, so the CLI reads the config
    file the daemon loaded instead. Config's bare default is never used: it is
    relative, a lock under the caller's cwd coordinates with nobody, and the
    mkdir in browser_admission left a stray data/ wherever it ran.
    """
    for candidate in (db_path, os.environ.get("ISTOTA_DB_PATH")):
        if candidate is not None and str(candidate).strip():
            return Path(candidate)
    from istota.config import load_config

    config = load_config()
    # A relative path is relative to the daemon's cwd, which this process
    # cannot know, so it names no lock anybody else holds.
    if config.config_path is not None and Path(config.db_path).is_absolute():
        return Path(config.db_path)
    raise BrowserAdmissionUnconfigured(
        "Browser admission cannot find the framework database: no db_path was "
        "passed, ISTOTA_DB_PATH is unset and no config file names an absolute "
        "db_path. No page request was sent."
    )


@contextmanager
def browser_admission(*, db_path=None, queue_timeout=QUEUE_WAIT_TIMEOUT):
    database = _admission_database(db_path)
    lock_path = database.resolve().parent / "browser-admission.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # Never unlink: waiters must continue to contend on the same inode.
    with exclusive_lock(
        lock_path, timeout_seconds=queue_timeout, on_timeout=_queue_timeout,
    ):
        yield


class BrowserIdentityMissing(ValueError):
    """A browser request named no user, so the API would refuse it."""


def browser_api_auth() -> dict[str, str]:
    """The header that lets this process name a user to the browser API (#884)."""
    token = os.environ.get(BROWSER_API_TOKEN_VAR, "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def browser_call(method, url, **kwargs):
    """One browser API request, for a caller already holding admission.

    Refuses a request carrying no ``X-Istota-User``. The API answers one with
    400 ``user_scope_required``, and every caller reads a non-ok answer as an
    empty page, so a caller that forgot the header lost its content silently
    (ISSUE-557: every briefing browse block, and the evening FinViz data).
    A ``ValueError`` so the handlers that already catch ``browser_headers``'
    refusal catch this one too.
    """
    headers = kwargs.get("headers") or {}
    if not headers.get("X-Istota-User"):
        raise BrowserIdentityMissing(
            f"browser request to {url} names no user (X-Istota-User); "
            "pass browser_headers() or browser_headers(user_id)"
        )
    kwargs["headers"] = {**headers, **browser_api_auth()}
    # httpx.delete deliberately has no body parameter; the state endpoint
    # needs a JSON selection while retaining the same admission lock.
    if method == "delete" and "json" in kwargs:
        return httpx.request(method, url, **kwargs)
    return getattr(httpx, method)(url, **kwargs)


def browser_request(
    method, url, *, db_path=None, queue_timeout=QUEUE_WAIT_TIMEOUT, page_url=None, typed="", **kwargs,
):
    """Start the HTTP timeout only after the browser admits this caller.

    A task's request that opens a page, a ``url`` in its JSON, is asked about at the
    outbound checkpoint, and so is one that acts on a page already open: ``page_url`` is
    where that is ("" when nobody could say) and ``typed`` the text the model puts into
    it. Raises `OutboundRefused` before anything is sent. It asks before it waits for the
    browser, which an answer that takes a model call would stop for everybody. The daemon
    has no checkpoint client, so its own calls ask nothing.

    It also raises it in place of an answer from a page on a blocked site, where the browser
    may end up after any request. That one has been made by then.
    """
    out = _outgoing(kwargs.get("json"), page_url, typed)
    client = process_client()
    if client is not None and out is not None:
        if client.hold_seconds and "@" in urlsplit(out.url).netloc:
            # WebFetch never opens one. Here only where the user may be asked about it, since
            # what stands before the host can read as the site.
            client.done("browser", out.destination, port=out.port, refused=True)
            raise OutboundRefused(USER_NAME_REFUSED)
        verdict = client.ask(out)
        if not verdict.allowed:
            raise OutboundRefused(refusal(verdict, out.destination))
    with browser_admission(db_path=db_path, queue_timeout=queue_timeout):
        response = browser_call(method, url, **kwargs)
    # A request that opens nothing is read from an open page, which can have moved on.
    if client is None or (out is None and not client.strict):
        return response
    answer = _answer(response)
    verdict = _ask_landed(client, out, answer)
    if out is not None:
        try:
            _report(client, out, response, answer if verdict.allowed else {})
        except Exception as exc:  # noqa: BLE001 - recording never decides
            logger.warning("outbound_checkpoint_unavailable path=browser: %s", type(exc).__name__)
    if not verdict.allowed:
        raise OutboundRefused(refusal(verdict, ""))
    return response


_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
_WEB_SCHEME = re.compile(r"(https?):[/\\]*", re.IGNORECASE)
#: Where an answer of the browser API has text of the page.
_PAGE_FIELDS = ("title", "text", "markdown", "links", "elements")
#: Here for an answer that is a picture of it.
_PICTURE = "picture"


def _outgoing(payload, page_url, typed) -> Outgoing | None:
    """What a request sends to a site, or None for one that reaches none."""
    if page_url is not None:
        address = _address(page_url)
        host, port = address[1:] if address else ("", 443)
        return Outgoing("browser", host, port=port, text=typed)
    asked = payload.get("url") if isinstance(payload, dict) else None
    if not isinstance(asked, str) or not asked.strip() or _is_refused_scheme(asked.strip()):
        return None
    address = _address(asked)
    if address is None:
        # No host to be found, which the checkpoint notes as a gap in the record.
        return Outgoing("browser", destination="", url=asked)
    return Outgoing("browser", address[1], port=address[2], url=address[0])


def _is_refused_scheme(url: str) -> bool:
    """Whether the browser API opens nothing for ``url``, as `literal_url` there says."""
    return _WEB_SCHEME.match(url) is None and _SCHEME.match(url) is not None


def _address(url) -> tuple[str, str, int] | None:
    """``url`` as Chrome's address bar reads it, with its host and port. None for one the
    browser API does not open: another scheme than http and https, or no host."""
    url = url.strip() if isinstance(url, str) else ""
    if _is_refused_scheme(url):
        return None
    web = _WEB_SCHEME.match(url)
    scheme, rest = (web[1].lower(), url[web.end():]) if web else ("https", url.lstrip("/\\"))
    # A backslash is a slash there, up to the query.
    path = re.match(r"[^?#]*", rest)[0]
    rest = path.replace("\\", "/") + rest[len(path):]
    try:
        parts = urlsplit(f"{scheme}://{rest}")
        host, port = unquote(parts.hostname or ""), parts.port
        # Chrome answers with this spelling, and a host is one row.
        host = host if host.isascii() else host.encode("idna").decode("ascii")
    except ValueError:
        return None
    if not host:
        return None
    return f"{scheme}://{rest}", host, port or (80 if scheme == "http" else 443)


def _answer(response) -> dict:
    """What the browser API says, with the page's address as ``url``. A picture has it in a
    header."""
    try:
        answer = response.json()
    except ValueError:
        answer = None
    if isinstance(answer, dict):
        return answer
    is_picture = response.headers.get("content-type", "").startswith("image/")
    return {"url": _pictured_url(response), _PICTURE: is_picture}


def _ask_landed(client, out: Outgoing | None, answer: dict) -> Verdict:
    """Ask about the page the browser ended on. It is counted, and refused only for a block,
    since the browser is there already. Where some site is blocked, a page that nobody can
    name is refused too, and so is one that could not be asked about."""
    try:
        has_page = any(answer.get(name) for name in (*_PAGE_FIELDS, _PICTURE, "recovery")) or any(
            action.get("candidates") for action in _dicts(answer.get("actions")))
        landed = _address(answer.get("url"))
        if landed is None:
            return Verdict(not (client.strict and has_page), UNCHECKED)
        if out is not None and landed[1] == out.destination:
            return Verdict(True)
        if out is None and not has_page:
            return Verdict(True)
        verdict = client.ask(
            Outgoing("browser", landed[1], port=landed[2], url=landed[0], redirect=True))
        return Verdict(verdict.allowed or verdict.reason not in (BLOCKED, UNCHECKED), verdict.reason)
    except Exception as exc:  # noqa: BLE001 - as `client.on_failure`
        logger.warning("outbound_checkpoint_unavailable path=browser: %s", type(exc).__name__)
        return Verdict(not client.strict, UNCHECKED)


def _report(client, out: Outgoing, response, answer: dict) -> None:
    """Tell the checkpoint how much came back, and what stood on the page."""
    links = [link.get("href") for link in _dicts(answer.get("links"))]
    links += [element.get("href") for element in _dicts(answer.get("elements"))]
    client.done(
        "browser", out.destination, port=out.port, bytes_received=len(response.content),
        given_urls=[link for link in links if isinstance(link, str)],
        given_text="\n".join(_strings([answer.get(name) for name in _PAGE_FIELDS])),
    )


def _pictured_url(response):
    """Where the page of a screenshot was: the capture record, or else its site alone."""
    try:
        return json.loads(response.headers.get("X-Browse-Capture") or "")["page"]["url"]
    except (ValueError, TypeError, KeyError):
        pass
    try:
        return json.loads(response.headers.get("X-Browse-Page-Site") or "")
    except ValueError:
        return None


def _dicts(value) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return [text for item in items for text in _strings(item)]
