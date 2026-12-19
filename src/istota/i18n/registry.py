"""The English templates every translated string comes from, one per id.

A template is the text code renders, with ``{name}`` placeholders that code
fills in after any translation, so a value somebody else wrote (a subject, a
recipient) never reaches the translator. English is the only source anyone
edits; `store` keeps each language's translation keyed by ``(language, id)``
with the `source_sha256` it was made from, so an edited template translates
again without anyone tracking it.

Each converted surface adds its templates to `_TEMPLATES`. `_check_registry`
holds the rules below at import, and `tests/test_i18n_registry.py` holds them
in the suite.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass

from istota.i18n import validate


@dataclass(frozen=True)
class Template:
    id: str
    english: str
    # One line for the translator: where the text appears, what a placeholder holds.
    note: str = ""
    # States what happened to an email or what an answer will do; such a
    # translation also passes the back-translation check before it is stored.
    safety: bool = False
    # Substrings a translation keeps verbatim, such as "!drafts send".
    protected: tuple[str, ...] = ()


_ID = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$")

_TEMPLATES: tuple[Template, ...] = (
    # Held mail answered away from its card: the notices and link notes
    # (`mail.draft_answers`), the recipients shown in them (`commands._visible_recipients`),
    # and the acks a reply on Talk or WhatsApp gets (`commands.release_draft_reply`).
    Template(
        id="draft.notice.single",
        english=('Held for your approval: email to {recipients}, "{subject}". '
                 "Reply here to send or discard it, or review it first: {link} "
                 "(works once, until {until})."),
        note=("Chat notice about one outgoing email waiting for approval; a reply sends or "
              "discards it. {recipients} are addresses, {subject} the email's subject, "
              "{link} a review page, {until} a time."),
        safety=True,
    ),
    Template(
        id="draft.notice.link_only",
        english=('Held for your approval: email to {recipients}, "{subject}". '
                 "Review it to send or discard it: {link} (works once, until {until})."),
        note=("Chat note about one outgoing email waiting for approval, posted where a reply "
              "does not answer it. {link} is a review page, {until} a time."),
        safety=True,
    ),
    Template(
        id="draft.notice.multi_header",
        english="Emails held for your approval: {count}. Review each one to send or discard it:",
        note=("First line of a chat notice listing several outgoing emails waiting for approval, "
              "one link each below. {count} is a number; keep the number after the colon."),
        safety=True,
    ),
    Template(
        id="draft.notice.multi_line",
        english='#{id} to {recipients}, "{subject}": {link}',
        note=("One email in that list: #{id} is the draft's number, {recipients} its addresses, "
              "{subject} its subject, {link} its review page."),
    ),
    Template(
        id="draft.notice.multi_footer",
        english="Links work once, until {until}.",
        note="Last line of that list. {until} is a time.",
    ),
    Template(
        id="draft.subject.none",
        english="(no subject)",
        note="Shown in place of the subject of an email that has none.",
    ),
    Template(
        id="draft.recipients.none",
        english="(no recipients)",
        note="Shown in place of the address list of an email that has no visible recipients.",
    ),
    Template(
        id="draft.recipients.bcc",
        english="(+{count} bcc)",
        note="After an email's address list: how many blind-copy recipients it also has. {count} is a number.",
    ),
    Template(
        id="draft.ack.discarded",
        english="Discarded #{id}. Nothing was sent to {recipients}.",
        note="Reply after the user declined a held email. #{id} is the draft's number, {recipients} its addresses.",
        safety=True,
    ),
    Template(
        id="draft.ack.not_waiting",
        english="Draft #{id} isn't waiting any more.",
        note="Reply when the held email the user answered was already sent or discarded elsewhere.",
        safety=True,
    ),
    Template(
        id="draft.ack.sent",
        english="Sent #{id} to {recipients} (`{message_id}`).",
        note="Reply after a held email was sent. {message_id} is the email's technical id.",
        safety=True,
    ),
    Template(
        id="draft.ack.sent_unrecorded",
        english=("#{id} **was sent** to {recipients} (`{message_id}`), but recording it "
                 "failed: {error}. Do not resend it. A reply on this thread may not route "
                 "back to this conversation."),
        note=("Reply when a held email went out but could not be recorded. {error} is an "
              "untranslated error text. The email must not be sent again."),
        safety=True,
    ),
    Template(
        id="draft.ack.send_refused",
        english="Couldn't send #{id}: {error}",
        note="Reply when a held email could not be sent. {error} is an untranslated reason.",
        safety=True,
    ),
    Template(
        id="draft.ack.send_failed",
        english=("Sending #{id} failed: {error}. The draft is still waiting — "
                 "try `!drafts send {id}` again."),
        note=("Reply when sending a held email failed and it can be tried again with the "
              "command shown. {error} is an untranslated error text."),
        safety=True,
        protected=("!drafts send",),
    ),
)


def _check_registry(templates: Iterable[Template]) -> dict[str, Template]:
    """``templates`` keyed by id, or ValueError naming the first broken one.

    The rules: an id matching `_ID`, unique; placeholders only in the
    ``{name}`` form `validate.placeholders` reads, with no other brace; every
    protected substring present in the English; no control character but
    ``\\n``; and no surrounding whitespace, since a stored translation is
    stripped and must be able to match the English line for line.
    """
    checked: dict[str, Template] = {}
    for template in templates:
        if not isinstance(template.id, str) or not _ID.fullmatch(template.id):
            raise ValueError(f"template id {template.id!r} is not a dotted lowercase id")
        if template.id in checked:
            raise ValueError(f"template id {template.id!r} is declared twice")
        english = template.english
        if not isinstance(english, str) or not english.strip():
            raise ValueError(f"template {template.id!r} has no English")
        if english != english.strip():
            raise ValueError(f"template {template.id!r} starts or ends with whitespace")
        if validate.has_control(english):
            raise ValueError(f"template {template.id!r} holds a control character")
        if validate.has_stray_brace(english):
            raise ValueError(f"template {template.id!r} has a brace outside a {{name}} placeholder")
        note = template.note
        if not isinstance(note, str) or "\n" in note or validate.has_control(note):
            raise ValueError(f"template {template.id!r} has a note that is not one plain line")
        if not isinstance(template.protected, tuple):
            raise ValueError(f"template {template.id!r} must list protected strings as a tuple")
        for kept in template.protected:
            if not isinstance(kept, str) or not kept or kept not in english:
                raise ValueError(f"template {template.id!r} protects {kept!r}, which its English lacks")
        checked[template.id] = template
    return checked


TEMPLATES: dict[str, Template] = _check_registry(_TEMPLATES)


def get(template_id: str) -> Template:
    """The template for ``template_id``. KeyError for an unknown id: a programming error."""
    return TEMPLATES[template_id]


def source_sha256(template: Template) -> str:
    """What a stored translation was made from: the English, the note and the flags.

    The note and the flags are in it because both change what the translator
    is asked, so editing either makes every language translate the template again.
    """
    flags = json.dumps({"protected": list(template.protected), "safety": bool(template.safety)},
                       sort_keys=True)
    material = "\0".join((template.english, template.note, flags))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()
