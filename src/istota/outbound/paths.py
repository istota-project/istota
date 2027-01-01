"""The ways out of a task that ask the checkpoint, what each one can count, and the ways
nothing asks about. Admin > Network access shows both to an admin, word for word."""

from __future__ import annotations

from dataclasses import dataclass

_BOTH_WAYS = frozenset({"bytes_sent", "bytes_received"})


@dataclass(frozen=True)
class Path:
    label: str
    #: The byte columns this path fills. The others stay NULL, never 0.
    counts: frozenset[str]
    #: What an admin is told about it.
    sentence: str


@dataclass(frozen=True)
class NotCovered:
    label: str
    reason: str


PATHS: dict[str, Path] = {
    "shell": Path(
        "Programs", _BOTH_WAYS,
        "Sites that programs run by the task connected to. The traffic is encrypted, so "
        "only the site and the amount of data are known.",
    ),
    "broker": Path(
        "Programs with a stored credential", _BOTH_WAYS,
        "Requests from programs to a site that one of the stored credentials is for.",
    ),
    "web_fetch": Path(
        "WebFetch", _BOTH_WAYS,
        "Web pages the task read, and the pages those sent it on to. An address the model "
        "wrote itself counts as data sent. An address it was given does not.",
    ),
    "browser": Path(
        "Browser", _BOTH_WAYS,
        "Pages the task opened in the browser, and the text it typed into them.",
    ),
    "mail": Path(
        "Mail", frozenset({"bytes_sent"}),
        "Every address the task sent mail to, with the size of the message.",
    ),
    "share": Path(
        "Shares", frozenset(),
        "Who got access to a file, a page or an event, and what was made public. A public "
        "link is recorded when it is made, whether or not somebody opens it.",
    ),
    "skill": Path(
        "Skill commands", frozenset(),
        "Sites that Istota's own commands looked up, such as a calendar or a mail server. "
        "The amount of data is not known.",
    ),
}

NOT_COVERED: dict[str, NotCovered] = {
    "page_requests": NotCovered(
        "What a web page loads by itself",
        "The browser fetches it without asking. Only the page the task opened is recorded.",
    ),
    "web_search": NotCovered(
        "The words of a web search",
        "They go to the search service or the model provider, whatever the search is about.",
    ),
    "devbox": NotCovered(
        "The development container",
        "It has its own network connection, which Istota does not see into.",
    ),
    "plugins": NotCovered(
        "Skill plugins",
        "They are written by others, and nothing makes them ask first.",
    ),
    "own_connections": NotCovered(
        "Google Workspace and stock prices",
        "The program and the library these skill commands use (gws and curl_cffi) connect "
        "on their own, without telling the command. So does any other program a skill "
        "command starts. Whom a Drive, Calendar or Chat command shares with is under Shares, "
        "but not a Chat space whose settings open it to an organisation, nor a change to a "
        "message that was already sent.",
    ),
    "answers": NotCovered(
        "Answers, notes and alerts",
        "They go to the user's own chats, or into the room the task was asked in, whose "
        "members read them.",
    ),
    "shared_places": NotCovered(
        "Places that others already read",
        "A group's notes and files, a shared folder, calendar or document. What a task "
        "writes there reaches everybody who can open it, and Istota does not look up who "
        "that is.",
    ),
    "repositories": NotCovered(
        "Repositories",
        "An issue, a comment or a push shows as a site under Programs. Who can read the "
        "repository is not known.",
    ),
    "live_location": NotCovered(
        "Location shared with a room for a time",
        "The owner approves it on a card that names the room and its readers. Nothing "
        "leaves until somebody there asks.",
    ),
    "numeric_address": NotCovered(
        "Skill commands that connect to a numeric address",
        "A command is noticed when it looks up a name. An address like 203.0.113.5 can be "
        "used without that.",
    ),
    "heartbeat": NotCovered(
        "Heartbeat checks",
        "They run on a timer and belong to no task.",
    ),
    "skill_jobs": NotCovered(
        "Scheduled jobs that run one skill command",
        "The command is fixed in the job, so nothing a task reads can change it.",
    ),
    "later_work": NotCovered(
        "Work done after the task has ended",
        "A task can add a feed, for example. Istota fetches the feed later, for no task.",
    ),
}
