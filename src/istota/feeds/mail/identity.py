"""Who a message is from, for grouping, and which mail is left out.

Both read headers and nothing else: a mapping of lower-cased header names to
their values in wire order, decoded and unfolded. Fixed rules, no model call.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from email.utils import getaddresses

Headers = Mapping[str, Sequence[str]]

SKIP_AUTH = "auth"
SKIP_TRANSACTIONAL = "transactional"


@dataclass(frozen=True)
class Identity:
    """``value`` is ``list:<id>``, ``from:<address>`` or ``label:all``;
    ``title`` names the feed made for an identity not seen before."""

    value: str
    title: str


def label_identity(label_name: str) -> Identity:
    """The one identity of all mail of a source that is grouped by its label."""
    return Identity("label:all", label_name)


def mail_identity(headers: Headers, text: str = "") -> Identity:
    """The ``List-Id`` when there is one, otherwise the From address.

    ``text`` is the words of the mail, where Substack names the newsletter.
    """
    name, address = _sender(headers)
    list_id, phrase = _list_id(headers)
    if not list_id:
        return Identity(f"from:{address.lower()}", name or address)
    if phrase and not _is_machine_phrase(phrase, list_id):
        title = phrase
    else:
        slug = list_id.removesuffix(".substack.com")
        title = (_substack_title(slug, name, text) if slug != list_id else name) or address
    return Identity(f"list:{list_id}", title)


# The lines Substack writes itself, with the newsletter's name in them.
_SUBSTACK_NAME_RES = (
    re.compile(r"\bcurrently a free subscriber to (\S.{0,99}?)\. For the full experience"),
    re.compile(r"\bJoin the chat for (\S.{0,99}?) now in the\b"),
    re.compile(r"\bSubscribe to (\S.{0,99}?) to unlock the rest\b"),
)


def _substack_title(slug: str, name: str, text: str) -> str:
    """Substack gives the list no phrase and changes the From name from issue to
    issue: the author, the newsletter, or "Ellen from Harbour Notes"."""
    for pattern in _SUBSTACK_NAME_RES:
        found = pattern.search(text)
        if found:
            return found[1].strip()
    _, joined, newsletter = name.partition(" from ")
    # "Letters from the Harbour" is a whole name, and its address says so.
    is_whole = "".join(filter(str.isalnum, name.casefold())) == slug.replace("-", "")
    if joined and not is_whole:
        name = newsletter.strip().strip('"“”').strip()
    return slug if not name or "@" in name else name


def _first(headers: Headers, name: str) -> str:
    values = headers.get(name) or ("",)
    return " ".join(values[0].split())


def _sender(headers: Headers) -> tuple[str, str]:
    """The From name and address, as ``("", "unknown sender")`` without one."""
    people = getaddresses([_first(headers, "from")])
    name, address = people[0] if people else ("", "")
    return " ".join(name.split()), address or "unknown sender"


def _list_id(headers: Headers) -> tuple[str, str]:
    """The id, lower-cased, and the phrase before it. Both empty without a
    ``List-Id``; one written without brackets is the id as a whole."""
    value = _first(headers, "list-id")
    phrase, opened, rest = value.rpartition("<")
    list_id = "".join(rest.partition(">")[0].split()).lower() if opened else ""
    if not list_id:
        return value.strip("<> ").lower(), ""
    return list_id, phrase.strip().strip('"').strip()


# "8b7a1e2f1fmc list" in front of <8b7a1e2f1f.1234567.list-id.example.net>, the
# "mc" being Mailchimp's own addition.
_MACHINE_WORD_RE = re.compile(r"(?=[^\s]*\d)(?=[^\s]*[a-z])[a-z0-9_-]{8,}")


def _is_machine_phrase(phrase: str, list_id: str) -> bool:
    """Whether the phrase is itself an id, so that it names nothing to a person."""
    words = phrase.casefold().split()
    if len(words) == 1 and ("@" in words[0] or words[0] in list_id):
        # "harbour" is a name although it is in harbour.example.com.
        return "." in words[0] or "@" in words[0] or not words[0].isalpha()
    return bool(_MACHINE_WORD_RE.fullmatch(words[0])) and (
        len(words) == 1 or words[0].removesuffix("mc") in list_id
    )


_SUBJECT_MAX_CHARS = 300
_SUBJECT_PREFIX_RE = re.compile(r"^(?:(?:re|fwd?)\s*:\s*|\[[^\[\]]{0,60}\]\s*)+")

# A few words of a sender's name: "your harbour notes login link".
_NAME = r"(?:\S+ ){0,3}?"
_SECRET = (
    r"(?:sign[- ]?in|log[- ]?in|login|magic|verification|security|one[- ]time|"
    r"access|confirmation|authentication)"
)

# Each is anchored to the start of the subject or is a whole phrase that mail
# of the kind uses, because a miss costs one stray entry and a wrong match
# costs a message nobody is told about.
_AUTH_SUBJECT_RE = re.compile(
    r"^(?:sign|log)[- ]?in to\b"
    r"|^(?:finish|complete|continue) (?:signing|logging) in\b"
    r"|^(?:confirm|verify|approve|complete|finish) your (?:e-?mail|account|identity|(?:sign|log)[- ]?in)\b"
    r"|^reset your password\b"
    r"|^password reset\b"
    rf"|^\d{{4,8}} is your {_NAME}(?:code|passcode|password|pin)\b"
    rf"|\byour {_NAME}{_SECRET} (?:link|code|passcode|password)\b"
    r"|\bverification code\b"
    r"|\bone[- ]time (?:passcode|password|code)\b"
)

_TRANSACTIONAL_SUBJECT_RE = re.compile(
    # "Your receipt from Example", "Your Example invoice is ready", "Invoice
    # #12", and not "Receipts of the week" or "Invoice from the future".
    rf"^your {_NAME}(?:receipt|invoice)"
    r"(?:$| ?[#(\[:]| [-–—] | (?:from|for)\b| (?:no|nr|number)\b| \d| is (?:ready|available|attached|due)\b)"
    r"|^(?:new )?(?:receipt|invoice)(?:$| ?[#:]| (?:no|nr|number)\b| \S*\d"
    r"| for (?:your\b|order\b|payment\b|invoice\b|#))"
    r"|^(?:new )?invoice from (?!the\b|an?\b)"
    r"|^(?:order|payment|purchase) (?:confirmation|receipt)\b"
    rf"|^(?:your {_NAME})?payment (?:failed|declined|received|due|overdue|unsuccessful)"
    r"(?:$|[^\w\s]| [-–—(#]| (?:for|from|on|to)\b)"
    rf"|^your {_NAME}payment (?:was|is|has|could not)\b"
    r"|^(?:we couldn[’']t|we could not|unable to) process your payment\b"
    r"|^your (?:credit |debit )?card (?:was|has been) declined\b"
    r"|^update your (?:payment|billing)\b"
    r"|^thank(?:s| you) for your (?:payment|purchase|order)\b"
    rf"|^your {_NAME}(?:subscription|membership) (?:will renew|renews|has been renewed|was renewed)\b"
)

# "$30.00 payment to Example was unsuccessful again". Said of a mailing list too:
# Substack sends its own payment mail under the newsletter's List-Id.
_PAYMENT_FAILED_RE = re.compile(
    r"^(?:your|\S{0,4}\d[\d.,]*\S{0,4}(?: \S{1,4})?) payment (?:to|for) .{1,200}? (?:was|is) unsuccessful\b"
)


_CONFIRMATION_SUBJECT_RE = re.compile(
    rf"^(?:please,? )?(?:confirm|verify|activate|complete) your {_NAME}"
    r"(?:subscription|sign[- ]?up|registration|e-?mail)\b"
)


def is_confirmation(headers: Headers) -> bool:
    """Whether this asks its reader to confirm a subscription or an address.

    By the subject alone, and in English only. Asked before :func:`skip_reason`,
    which passes all mail with a ``List-Id``, as many of these have.
    """
    return bool(_CONFIRMATION_SUBJECT_RE.search(_bare_subject(headers)))


def _bare_subject(headers: Headers) -> str:
    """The start of the subject in lower case, without "Re:" and "[List]"."""
    subject = _first(headers, "subject")[:_SUBJECT_MAX_CHARS].lower()
    return _SUBJECT_PREFIX_RE.sub("", subject)


def skip_reason(
    headers: Headers, *, skip_auth: bool = True, skip_transactional: bool = True,
) -> str | None:
    """Why this message is left out, or ``None`` when it is not.

    Mail with a ``List-Id`` never is, a failed payment excepted. ``skip_auth`` is for the sign-in mail of
    any service, since a task that may read feeds could otherwise read a login
    link. Istota's own is left out before this is asked (``mail.marks``).
    """
    subject = _bare_subject(headers)
    if skip_transactional and _PAYMENT_FAILED_RE.search(subject):
        return SKIP_TRANSACTIONAL
    if _list_id(headers)[0]:
        return None
    if skip_auth and _AUTH_SUBJECT_RE.search(subject):
        return SKIP_AUTH
    if skip_transactional and _TRANSACTIONAL_SUBJECT_RE.search(subject):
        return SKIP_TRANSACTIONAL
    return None
