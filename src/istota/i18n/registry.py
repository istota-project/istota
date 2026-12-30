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
        safety=True,
    ),
    Template(
        id="draft.notice.from",
        english="It is sent from {address}.",
        note=("A line under any of these notices, when the email leaves from another address than "
              "the assistant's usual one or is written as the user. {address} is the address it "
              "leaves from, on the assistant's side, often with the sender's name before it."),
        safety=True,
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
        safety=True,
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
    # A scheduled job's declared network requests, posted with a one-use approval link
    # into the private Talk room or WhatsApp chat whose task wrote the job
    # (`rooms.job_approval_links`).
    Template(
        id="job_approval.notice",
        english=('"{job}" asks for network access before it runs: {entries}. '
                 "Review it and approve or deny it here: {link} (works once, until {until}). "
                 "A reply here does not approve it."),
        note=("Chat notice about a scheduled job waiting for its owner to approve its network "
              "access. {job} is the job's name, {entries} a list of host names and access kinds, "
              "{link} a review page, {until} a time."),
        safety=True,
    ),
    Template(
        id="job_approval.entry.open",
        english="full access",
        note="In that notice's list: the job asks to reach any address on the internet.",
        safety=True,
    ),
    Template(
        id="job_approval.entry.public",
        english="public access",
        note=("In that notice's list: the job asks to read public web pages, holding none of "
              "its owner's data."),
        safety=True,
    ),
    Template(
        id="job_approval.entries.more",
        english="(+{count} more)",
        note="After that notice's list when it was cut short: how many more it asks for. {count} is a number.",
    ),
    # Why a room its group runs does not get the group's notes and files
    # (`groups.room_notice`). A name is the person's own text from the app, and
    # `room_notice.usable_name` decides whether it is shown at all.
    Template(
        id="room_audience.user.one",
        english=('I\'m not using the notes and files of the group "{group}" here, because {name} '
                 "isn't in that group. An owner can add {name} on the Groups page."),
        note=("Chat message to a group conversation. {group} is a group's name, {name} a person's. "
              "The Groups page is a page of the web app."),
    ),
    Template(
        id="room_audience.user.many",
        english=('I\'m not using the notes and files of the group "{group}" here, because these '
                 "people aren't in that group: {names}. An owner can add them on the Groups page."),
        note="The same message about several people. {names} is a list of names.",
    ),
    Template(
        id="room_audience.user.unnamed",
        english=('I\'m not using the notes and files of the group "{group}" here, because someone '
                 "here isn't in that group. An owner can add them on the Groups page."),
        note="The same message when no name can be shown, about one person or several.",
    ),
    Template(
        id="room_audience.guest.named",
        english=('I\'m not using the notes and files of the group "{group}" here, because I can\'t '
                 "match {names} to anyone in that group."),
        note=("The same message about people in the conversation who have no account known here. "
              "{names} is one name or a list of names."),
    ),
    Template(
        id="room_audience.guest.unnamed",
        english=('I\'m not using the notes and files of the group "{group}" here, because there is '
                 "someone here I can't identify."),
        note="The same message when no name can be shown, about one person or several.",
    ),
    Template(
        id="room_audience.bot",
        english=('I\'m not using the notes and files of the group "{group}" here, because another '
                 "bot reads this room. A new conversation without it would work."),
        note="The same message when the only one in the way is another chat bot.",
    ),
    Template(
        id="room_audience.also.guest_named",
        english="I also can't match {names} to anyone in that group.",
        note=("A sentence after the message about people who are not in the group. {names} is one "
              "name or a list of names of further people."),
    ),
    Template(
        id="room_audience.also.guest_unnamed",
        english="There is also someone here I can't identify.",
        note="The same further sentence when no name can be shown, about one person or several.",
    ),
    Template(
        id="room_audience.also.bot",
        english="Another bot reads this room too. A new conversation without it would work.",
        note="Last sentence of the message when another chat bot is in the way as well.",
    ),
    Template(
        id="room_audience.names.one_more",
        english="{names} and one other",
        note="A list of names in those messages that leaves out one person.",
    ),
    Template(
        id="room_audience.names.more",
        english="{names} and {count} others",
        note="A list of names in those messages that leaves people out. {count} is a number of two or more.",
    ),
    # The signed-out review page a held-draft link opens (`DraftReviewLink.svelte`),
    # the card it draws the draft with (`DraftCard.svelte`), the hold reason
    # (`holdReason.ts`) and the page frame (`PublicPage.svelte`). The page keeps
    # each English as a literal beside its id; `tests/test_i18n_page_strings.py`
    # holds the two equal.
    Template(
        id="page.draft_review.pending_heading",
        english="An email waiting for your approval",
        note="Heading of a web page showing one outgoing email that waits for the reader to send or discard it.",
    ),
    Template(
        id="page.draft_review.held_because",
        english="Held because {reason}.",
        note="Line under that heading. {reason} is the end of the sentence, such as 'a recipient is not on your trusted list'.",
    ),
    Template(
        id="page.draft_review.expires",
        english="This link works once, until {expires}.",
        note="Under the email on that page. {expires} is a day and time.",
    ),
    Template(
        id="page.draft_review.still_waiting",
        english="It is still waiting for your approval in !drafts and the notification bell.",
        note="Tells the reader where the email can still be answered: the !drafts command and the notification bell.",
        safety=True,
    ),
    Template(
        id="page.draft_review.resolved_heading",
        english="This email isn’t waiting any more",
        note="Page heading when the email was already sent or discarded.",
        safety=True,
    ),
    Template(
        id="page.draft_review.resolved_answered",
        english="It is being sent, or was answered somewhere else. Nothing more was done here.",
        note="Under that heading, after the reader pressed Send or Discard.",
        safety=True,
    ),
    Template(
        id="page.draft_review.resolved_body",
        english="It was already sent or discarded. There is nothing more to do here.",
        note="Under that heading, when the page was opened.",
        safety=True,
    ),
    Template(
        id="page.draft_review.dead_heading",
        english="This link can’t be used",
        note="Page heading when the review link was already used or has expired.",
    ),
    Template(
        id="page.draft_review.dead_body",
        english="It was already used, or it has expired.",
        note="Under that heading.",
    ),
    Template(
        id="page.draft_review.dead_after",
        english=("If the email is still waiting, answer it from the notification bell, "
                 "its card in web chat, or with !drafts."),
        note="Second line under that heading: the other places the email can be answered.",
        safety=True,
    ),
    Template(
        id="page.draft_review.other_account_heading",
        english="This link belongs to another account",
        note="Page heading when the reader is signed in as a different user than the link was made for.",
    ),
    Template(
        id="page.draft_review.other_account_body",
        english="Sign out first, or open the link where you are not signed in.",
        note="Under that heading.",
    ),
    Template(
        id="page.draft_review.changed_heading",
        english="This email changed",
        note="Page heading when the email was edited after the page showed it.",
        safety=True,
    ),
    Template(
        id="page.draft_review.changed_body",
        english="It was edited after this page loaded, so nothing was sent or discarded.",
        note="Under that heading.",
        safety=True,
    ),
    Template(
        id="page.draft_review.changed_while_sending_body",
        english="It was edited while it was being sent, so nothing was sent. This link is used up.",
        note="Under that heading, when the edit landed during the send.",
        safety=True,
    ),
    Template(
        id="page.draft_review.sent_heading",
        english="Email sent",
        note="Page heading after the reader sent the email.",
        safety=True,
    ),
    Template(
        id="page.draft_review.sent_body",
        english="Sent {email} to {recipients}.",
        note=("Under that heading. {email} is the email's subject in quotes, or the words "
              "'the email'; {recipients} are addresses, or the words 'no one'."),
        safety=True,
    ),
    Template(
        id="page.draft_review.discarded_heading",
        english="Email discarded",
        note="Page heading after the reader discarded the email.",
        safety=True,
    ),
    Template(
        id="page.draft_review.discarded_body",
        english="Discarded {email}. Nothing was sent to {recipients}.",
        note=("Under that heading. {email} is the email's subject in quotes, or the words "
              "'the email'; {recipients} are addresses, or the words 'no one'."),
        safety=True,
    ),
    Template(
        id="page.draft_review.email_named",
        english="“{subject}”",
        note="An email named by its subject, in quotation marks; use this language's quotation marks.",
    ),
    Template(
        id="page.draft_review.email_unnamed",
        english="the email",
        note="An email that has no subject, as the object of 'Sent … to …' and 'Discarded …'.",
    ),
    Template(
        id="page.draft_review.no_one",
        english="no one",
        note="In place of the addresses of an email that has none, after 'to'.",
    ),
    Template(
        id="page.draft_review.close_page",
        english="You can close this page.",
        note="Last line after the email was sent or discarded.",
    ),
    Template(
        id="page.draft_review.send_failed_heading",
        english="This email couldn’t be sent",
        note="Page heading when sending failed.",
        safety=True,
    ),
    Template(
        id="page.draft_review.send_failed_body",
        english="Nothing was sent, and this link is used up.",
        note="Under that heading.",
        safety=True,
    ),
    Template(
        id="page.draft_review.sent_unrecorded_heading",
        english="Sent, but not recorded",
        note="Page heading when the email went out but could not be recorded.",
        safety=True,
    ),
    Template(
        id="page.draft_review.sent_unrecorded_body",
        english="The email went out, but recording it failed. Do not send it again.",
        note="Under that heading. The email must not be sent a second time.",
        safety=True,
    ),
    Template(
        id="page.draft_review.interrupted_heading",
        english="This page was interrupted",
        note="Page heading when the page's session lapsed or the request was refused before anything happened.",
    ),
    Template(
        id="page.draft_review.interrupted_body",
        english="Nothing was sent or discarded. Read the email again and answer from there.",
        note="Under that heading.",
        safety=True,
    ),
    Template(
        id="page.draft_review.unreachable_heading",
        english="Couldn’t reach {bot_name}",
        note="Page heading when the server did not answer. {bot_name} is the assistant's name.",
    ),
    Template(
        id="page.draft_review.unreachable_answered",
        english="The answer may not have arrived. Read the email again to see whether it is still waiting.",
        note="Under that heading, after the reader pressed Send or Discard.",
        safety=True,
    ),
    Template(
        id="page.draft_review.unreachable_body",
        english="Check the connection and try again.",
        note="Under that heading, when the page was opened.",
    ),
    Template(
        id="page.draft_review.error_heading",
        english="Something went wrong",
        note="Page heading for an unexpected failure.",
    ),
    Template(
        id="page.draft_review.error_answered",
        english="Read the email again to see whether it is still waiting.",
        note="Under that heading, after the reader pressed Send or Discard.",
    ),
    Template(
        id="page.draft_review.error_body",
        english="Try again in a moment.",
        note="Under that heading, when the page was opened.",
    ),
    Template(
        id="page.draft_review.read_again",
        english="Read it again",
        note="Button that loads the email again.",
    ),
    Template(
        id="page.draft_review.try_again",
        english="Try again",
        note="Button that loads the page again.",
    ),
    Template(
        id="page.draft_card.held_for_approval",
        english="Held for approval",
        note="Short label at the top of a card showing an outgoing email that waits for approval.",
    ),
    Template(
        id="page.draft_card.from",
        english="From",
        note="Field label on that card: the sender's address.",
        safety=True,
    ),
    Template(
        id="page.draft_card.to",
        english="To",
        note="Field label on that card: the recipients' addresses.",
        safety=True,
    ),
    Template(
        id="page.draft_card.cc",
        english="Cc",
        note="Field label on that card: the copy recipients' addresses.",
        safety=True,
    ),
    Template(
        id="page.draft_card.bcc",
        english="Bcc",
        note="Field label on that card: the blind-copy recipients' addresses.",
        safety=True,
    ),
    Template(
        id="page.draft_card.subject",
        english="Subject",
        note="Field label on that card: the email's subject.",
    ),
    Template(
        id="page.draft_card.attached",
        english="Attached",
        note="Field label on that card: the names of attached files.",
    ),
    Template(
        id="page.draft_card.no_recipients",
        english="(none)",
        note="In place of the recipients' addresses when there are none.",
    ),
    Template(
        id="page.draft_card.no_subject",
        english="(no subject)",
        note="In place of the subject of an email that has none.",
    ),
    Template(
        id="page.draft_card.message_body",
        english="Message body",
        note="Accessible name of the text box where the email's body is edited.",
    ),
    Template(
        id="page.draft_card.html_caption",
        english="The email is HTML. Its text is below, then the source.",
        note="Caption above the readable text of an email written in HTML.",
    ),
    Template(
        id="page.draft_card.addresses_heading",
        english="Addresses this email loads or links to",
        note="Heading over the list of web addresses the email's HTML fetches or links to.",
    ),
    Template(
        id="page.draft_card.loaded_caution",
        english=("One marked “Loaded when opened” is fetched as soon as the email is opened, "
                 "which can tell its sender it was read. A link is opened only if the reader clicks it."),
        note="Caption under that heading. Translate the quoted label exactly as page.draft_card.kind_loaded.",
    ),
    Template(
        id="page.draft_card.no_addresses",
        english="None.",
        note="In place of that list when the email loads and links to nothing.",
    ),
    Template(
        id="page.draft_card.addresses_incomplete",
        english="This list may be incomplete. The HTML source below holds every address the email reaches.",
        note="Caption under that list when it may be missing an address.",
    ),
    Template(
        id="page.draft_card.kind_loaded",
        english="Loaded when opened",
        note="Label beside a web address the email fetches as soon as it is opened, such as an image.",
    ),
    Template(
        id="page.draft_card.kind_form",
        english="Form sends to",
        note="Label beside a web address a form in the email submits to.",
    ),
    Template(
        id="page.draft_card.kind_link",
        english="Link",
        note="Label beside a web address the email links to.",
    ),
    Template(
        id="page.draft_card.html_source",
        english="HTML source",
        note="Label of a section that expands to show the email's HTML code.",
    ),
    Template(
        id="page.draft_card.task_also",
        english="This task also",
        note="Heading over a list of other things the task that wrote the email did, such as creating a calendar event.",
    ),
    Template(
        id="page.draft_card.show_whole",
        english="Show the whole message",
        note="Button that expands a shortened email body.",
    ),
    Template(
        id="page.draft_card.show_less",
        english="Show less",
        note="Button that shortens the email body again.",
    ),
    Template(
        id="page.draft_card.send",
        english="Send",
        note="Button that sends the email now.",
        safety=True,
    ),
    Template(
        id="page.draft_card.edit",
        english="Edit",
        note="Button that opens the email's body for editing.",
    ),
    Template(
        id="page.draft_card.discard",
        english="Discard",
        note="Button that throws the email away without sending it.",
        safety=True,
    ),
    Template(
        id="page.draft_card.save",
        english="Save",
        note="Button that saves the edited body.",
    ),
    Template(
        id="page.draft_card.cancel",
        english="Cancel",
        note="Button that leaves editing without saving.",
    ),
    Template(
        id="page.hold_reason.all_mode",
        english="every outbound message needs approval",
        note="End of the sentence 'Held because …': the user's setting holds every outgoing email.",
    ),
    Template(
        id="page.hold_reason.untrusted_recipient",
        english="a recipient is not on your trusted list",
        note="End of the sentence 'Held because …': an address is not one the user trusts.",
    ),
    Template(
        id="page.public.light_mode",
        english="Switch to light mode",
        note="Accessible name of a button that switches the page to its light colours.",
    ),
    Template(
        id="page.public.dark_mode",
        english="Switch to dark mode",
        note="Accessible name of a button that switches the page to its dark colours.",
    ),
    # The chat messages carrying a credential, Google or relic link
    # (`SkillProxy._serve_vault_link_request`, `google_workspace connect-link`, `relics link`, all
    # through `secret_links.issue_and_queue`), the caution a link not asked for
    # cleanly adds to its message and page (`secret_links.caution`), and the
    # Google access levels both show (`google_scopes.requested_services`).
    Template(
        id="link.credential.password",
        english=("Enter the password for `{name}` ({hosts}) here: {address}\n"
                 "It works once and expires at {expires}. I only send these when you ask for one."),
        note=("Chat message with a one-use link to a page where the user types a password. "
              "{name} is the credential's name, {hosts} the sites it is used on, {address} the link, "
              "{expires} a time."),
        safety=True,
    ),
    Template(
        id="link.credential.username_password",
        english=("Enter the username and password for `{name}` ({hosts}) here: {address}\n"
                 "It works once and expires at {expires}. I only send these when you ask for one."),
        note=("Chat message with a one-use link to a page where the user types a username and a "
              "password. {name} is the credential's name, {hosts} the sites it is used on, "
              "{address} the link, {expires} a time."),
        safety=True,
    ),
    Template(
        id="link.google.connect",
        english=("Connect your Google account ({services}) here: {address}\n"
                 "It works once and expires at {expires}. I only send these when you ask for one."),
        note=("Chat message with a one-use link that connects the user's Google account. "
              "{services} lists services with their access, {address} is the link, {expires} a time."),
        safety=True,
    ),
    Template(
        id="link.relic.device",
        english=("Open “{title}” here: {address}\n"
                 "It works once and expires at {expires}. The device you open it on can open the page "
                 "from then on, without signing in."),
        note=("Chat message with a one-use link that lets one phone, tablet or computer open a page the "
              "assistant made. {title} is the page's title, {address} the link, {expires} a time."),
        safety=True,
    ),
    Template(
        id="link.relic.share",
        english=("Look at “{title}” and choose how to share it here: {address}\n"
                 "Nothing is shared until you do. The link works once and expires at {expires}."),
        note=("Chat message with a one-use link to a page where the user shares a page the assistant made "
              "with other people. {title} is the page's title, {address} the link, {expires} a time."),
        safety=True,
    ),
    Template(
        id="link.relic.shared",
        english="You shared “{title}”. Anyone with this link can open it: {address}",
        note=("Chat message after the user shared a page the assistant made. {title} is the page's title, "
              "{address} the public link."),
        safety=True,
    ),
    Template(
        id="link.relic.shared_with",
        english="You shared “{title}” with {names}. They can open it here after signing in: {address}",
        note=("Chat message after the user shared a page the assistant made with other people of the same "
              "server. {title} is the page's title, {names} a list of people and groups, {address} the page."),
        safety=True,
    ),
    Template(
        id="link.caution.lead",
        english="This link was requested partway through other work.",
        note="Warning before a one-use link that was not the first thing asked for in a turn.",
        safety=True,
    ),
    Template(
        id="link.caution.credential",
        english="Only continue if you asked to give me a password.",
        note="Second sentence of that warning, on a link to a page where the user types a password.",
        safety=True,
    ),
    Template(
        id="link.caution.google_connect",
        english="Only continue if you want to connect your own Google account.",
        note="Second sentence of that warning, on a link that connects a Google account.",
        safety=True,
    ),
    Template(
        id="link.caution.relic_device",
        english="Only continue if you want to open the page it names on this device.",
        note="Second sentence of that warning, on a link that lets this device open one page.",
        safety=True,
    ),
    Template(
        id="link.caution.relic_share",
        english="Only continue if you want other people to be able to open the page it names.",
        note="Second sentence of that warning, on a link to a page where the user shares a page with others.",
        safety=True,
    ),
    Template(
        id="link.google.level.off",
        english="No access",
        note="Access level of a Google service such as Drive or Gmail.",
    ),
    Template(
        id="link.google.level.readonly",
        english="Read-only",
        note="Access level of a Google service such as Drive or Gmail.",
    ),
    Template(
        id="link.google.level.full",
        english="Read and write",
        note="Access level of a Google service such as Drive or Gmail.",
    ),
    Template(
        id="link.google.other_service",
        english="Other Google access",
        note="Row name in a list of Google services, for access that is none of the named services.",
    ),
    Template(
        id="link.google.other_level",
        english="Set by this server",
        note="Access level of that row: chosen by whoever runs the server.",
    ),
    # The credential link's page (`CredentialLink.svelte`).
    Template(id="page.secret.enter_heading", english="Enter a password",
             note="Heading of a page where the user types a password for a new credential."),
    Template(id="page.secret.update_heading", english="Update a password",
             note="Heading of a page where the user types a new password for a stored credential."),
    Template(id="page.secret.stored_heading", english="Saved",
             note="Heading once the password is stored."),
    Template(id="page.secret.stored_body",
             english="The password for {name} is stored. You can close this page and go back to the chat.",
             note="{name} is the credential's name, or the words 'this credential'.", safety=True),
    Template(id="page.secret.this_credential", english="this credential",
             note="Stands in for a credential's name in 'The password for … is stored.'"),
    Template(id="page.secret.cancelled_heading", english="Link cancelled",
             note="Heading once the user cancelled the one-use link."),
    Template(id="page.secret.cancelled_body", english="Nothing was stored. You can close this page.",
             note="Body once the user cancelled the one-use link.", safety=True),
    Template(id="page.secret.closed_heading", english="This link is closed",
             note="Heading once the link failed too many times."),
    Template(id="page.secret.closed_body",
             english="It failed too many times, so nothing was stored. Ask {bot_name} for a new one.",
             note="{bot_name} is the assistant's name.", safety=True),
    Template(id="page.secret.dead_heading", english="This link has expired or was already used",
             note="Heading for a one-use link that can no longer be used."),
    Template(id="page.secret.dead_body", english="Ask {bot_name} for a new one.",
             note="{bot_name} is the assistant's name; 'one' is a new link."),
    Template(id="page.secret.other_account_heading", english="This link belongs to another account",
             note="Heading when the reader is signed in as somebody else."),
    Template(id="page.secret.other_account_body",
             english="Sign out first, or open the link where you are not signed in.",
             note="What to do when the reader is signed in as somebody else."),
    Template(id="page.secret.expired_heading", english="This form expired",
             note="Heading when the form's security token ran out."),
    Template(id="page.secret.interrupted_heading", english="This form was interrupted",
             note="Heading when the form's request was refused before it was read."),
    Template(id="page.secret.open_form_again_body",
             english="Nothing was stored. Open the form again and try again.",
             note="Body under either of those headings.", safety=True),
    Template(id="page.secret.open_form_again", english="Open the form again",
             note="Button that loads the form again."),
    Template(id="page.secret.unreachable_heading", english="Couldn’t reach {bot_name}",
             note="Heading when the page could not reach the server. {bot_name} is the assistant's name."),
    Template(id="page.secret.unreachable_answered",
             english="The password may not have been saved. Open the link again to see whether it still works.",
             note="Body when the answer to a save was lost on the way.", safety=True),
    Template(id="page.secret.unreachable_body", english="Check the connection and try again.",
             note="Body when the page could not load."),
    Template(id="page.secret.open_link_again", english="Open the link again",
             note="Button that loads the page again."),
    Template(id="page.secret.try_again", english="Try again",
             note="Button that loads the page again."),
    Template(id="page.secret.error_heading", english="Something went wrong",
             note="Heading for an unexpected failure."),
    Template(id="page.secret.error_answered",
             english="Nothing was stored. Open the link again and try again.",
             note="Body for an unexpected failure after a save.", safety=True),
    Template(id="page.secret.error_body", english="Try again in a moment.",
             note="Body for an unexpected failure while loading."),
    Template(id="page.secret.refused", english="That was refused.",
             note="Shown when the password was refused and the server gave no reason."),
    Template(id="page.secret.tries_left_one", english="{count} try left.",
             note="After a refused password: {count} is 1, the attempts left before the link closes."),
    Template(id="page.secret.tries_left_other", english="{count} tries left.",
             note=("After a refused password: {count} is 2 or more, the attempts left. Phrase it so "
                   "no word agrees with the number, such as 'Attempts left: {count}.'")),
    Template(id="page.secret.credential", english="Credential",
             note="Label beside the credential's name."),
    Template(id="page.secret.used_on", english="Used on",
             note="Label beside the sites the credential is used on."),
    Template(id="page.secret.no_site", english="No site yet",
             note="Shown in place of the sites when there are none."),
    Template(id="page.secret.account", english="Account",
             note="Label beside the name of the user the credential is stored for."),
    Template(id="page.secret.expires", english="Link expires",
             note="Label beside the time the one-use link stops working."),
    Template(id="page.secret.username", english="Username", note="Label of the username field."),
    Template(id="page.secret.username_keep", english="Leave it empty to keep the stored one.",
             note="Hint under the username field when a username is already stored."),
    Template(id="page.secret.password", english="Password", note="Label of the password field."),
    Template(id="page.secret.password_help",
             english="This goes straight to {bot_name}’s credential store, not into the chat.",
             note="Hint under the password field. {bot_name} is the assistant's name.", safety=True),
    Template(id="page.secret.save", english="Save",
             note="Button that stores the password.", safety=True),
    Template(id="page.secret.cancel_link", english="Cancel this link",
             note="Button that cancels the one-use link without storing anything.", safety=True),
    # The page of a link that opens a relic on one device (`RelicDevice.svelte`).
    Template(id="page.relic_device.heading", english="Open on this device",
             note="Heading of a page that lets this phone, tablet or computer open one page the assistant made."),
    Template(id="page.relic_device.page", english="Page",
             note="Label beside the title of the page to be opened."),
    Template(id="page.relic_device.expires", english="Link expires",
             note="Label beside the time the one-use link stops working."),
    Template(id="page.relic_device.help",
             english=("From then on this browser opens the page without signing in. "
                      "It gets access to nothing else in {bot_name}."),
             note="What the button does. {bot_name} is the assistant's name.", safety=True),
    Template(id="page.relic_device.open", english="Open on this device",
             note="Button that lets this browser open the page and goes to it.", safety=True),
    Template(id="page.relic_device.opening", english="Opening…",
             note="Button text while the browser goes to the page."),
    Template(id="page.relic_device.cancel_link", english="Cancel this link",
             note="Button that cancels the one-use link without letting this browser in.", safety=True),
    Template(id="page.relic_device.cancelling", english="Cancelling…",
             note="Button text while the link is cancelled."),
    Template(id="page.relic_device.cancelled_heading", english="Link cancelled",
             note="Heading once the user cancelled the one-use link."),
    Template(id="page.relic_device.cancelled_body", english="No device was let in. You can close this page.",
             note="Body once the user cancelled the one-use link.", safety=True),
    Template(id="page.relic_device.used_heading", english="This link was already used",
             note="Heading for a one-use link that let another browser in."),
    Template(id="page.relic_device.used_body",
             english="It opened the page in another browser. Ask {bot_name} for a new link to open it here.",
             note="{bot_name} is the assistant's name."),
    Template(id="page.relic_device.too_many_heading", english="Too many devices",
             note="Heading when the page is open to as many devices as it may be."),
    Template(id="page.relic_device.too_many_body",
             english=("Ten devices can open this page already. Remove one in the web app, under Files > Relics, "
                      "then open this link again."),
             note="'Files > Relics' names a page of the app, which is in English; keep it.",
             protected=("Files > Relics",)),
    Template(id="page.relic_device.dead_heading", english="This link has expired or was already used",
             note="Heading for a one-use link that can no longer be used."),
    Template(id="page.relic_device.dead_body", english="Ask {bot_name} for a new one.",
             note="{bot_name} is the assistant's name; 'one' is a new link."),
    Template(id="page.relic_device.other_account_heading", english="This link belongs to another account",
             note="Heading when the reader is signed in as somebody else."),
    Template(id="page.relic_device.other_account_body",
             english="Sign out first, or open the link where you are not signed in.",
             note="What to do when the reader is signed in as somebody else."),
    Template(id="page.relic_device.interrupted_heading", english="This page was interrupted",
             note="Heading when the answer could not be checked, such as an expired page session."),
    Template(id="page.relic_device.open_again", english="No device was let in. Open the link again and try again.",
             note="Body under that heading, and for an unexpected failure after the button.", safety=True),
    Template(id="page.relic_device.open_link_again", english="Open the link again",
             note="Button that loads the page again."),
    Template(id="page.relic_device.try_again", english="Try again",
             note="Button that loads the page again."),
    Template(id="page.relic_device.unreachable_heading", english="Couldn’t reach {bot_name}",
             note="Heading when the page could not reach the server. {bot_name} is the assistant's name."),
    Template(id="page.relic_device.unreachable_body", english="Check the connection and try again.",
             note="Body when the page could not load."),
    Template(id="page.relic_device.unreachable_answered",
             english="The link may already be used. Open it again to see whether it still works.",
             note="Body when the answer to a button was lost on the way.", safety=True),
    Template(id="page.relic_device.error_heading", english="Something went wrong",
             note="Heading for an unexpected failure."),
    Template(id="page.relic_device.error_body", english="Try again in a moment.",
             note="Body for an unexpected failure while loading."),
    # The page of a link that shares a relic (`RelicShare.svelte`).
    Template(id="page.relic_share.heading", english="Share this page",
             note="Heading of a page where the user shares one page the assistant made with other people."),
    Template(id="page.relic_share.page", english="Page",
             note="Label beside the title of the page to be shared."),
    Template(id="page.relic_share.expires", english="Link expires",
             note="Label beside the time this one-use link stops working."),
    Template(id="page.relic_share.already",
             english=("This page is shared already. The version and the time you choose here apply to "
                      "everyone who can open it."),
             note="Shown when other people can open the page now.", safety=True),
    Template(id="page.relic_share.link_stays",
             english="The link stays the same.",
             note="After the text above, when the page has a public link now."),
    Template(id="page.relic_share.with",
             english="Share with",
             note="Label beside the names of the people and groups that get access.", safety=True),
    Template(id="page.relic_share.group",
             english="{name} (group)",
             note="A group in a list of people and groups. {name} is what it is called."),
    Template(id="page.relic_share.has_access",
             english="Has access now",
             note="Label beside the names of those who can open the page already.", safety=True),
    Template(id="page.relic_share.has_link",
             english="Anyone with the link",
             note="In that list, first, when the page has a public link now.", safety=True),
    Template(id="page.relic_share.signed_in",
             english="Whoever you share it with opens it after signing in.",
             note="What sharing with chosen people means.", safety=True),
    Template(id="page.relic_share.joiners",
             english="People who join the group later can open it too.",
             note="After that, when a group gets access.", safety=True),
    Template(id="page.relic_share.entries_apart",
             english="Each person has their own entries. Yours are not shared.",
             note="About what people save in the page, when each has their own.", safety=True),
    Template(id="page.relic_share.entries_together",
             english="They see and change the same entries as you, also those made already.",
             note="About what people save in the page, when all use the same. 'They' are the people it is shared with.", safety=True),
    Template(id="page.relic_share.link_too",
             english="Anyone with the link can open it as well. They do not see what is saved in the page.",
             note="What a public link means for a page that is shared with chosen people already.", safety=True),
    Template(id="page.relic_share.share", english="Share",
             note="Button that makes the public link.", safety=True),
    Template(id="page.relic_share.sharing", english="Sharing…",
             note="Button text while the public link is made."),
    Template(id="page.relic_share.cancel_link", english="Cancel this link",
             note="Button that cancels the one-use link without sharing anything.", safety=True),
    Template(id="page.relic_share.cancelling", english="Cancelling…",
             note="Button text while the link is cancelled."),
    Template(id="page.relic_share.shared_heading", english="The page is shared",
             note="Heading once the page has a public link."),
    Template(id="page.relic_share.address", english="Link to the page",
             note="Label of the public link, beside a button that copies it."),
    Template(id="page.relic_share.shared_in_chat",
             english="Anyone with this link can open the page. {bot_name} sends it to your chat as well.",
             note="Under the public link. {bot_name} is the assistant's name.", safety=True),
    Template(id="page.relic_share.shared_here",
             english="Anyone with this link can open the page. Copy it now.",
             note="Under the public link, when it could not be sent to a chat as well.", safety=True),
    Template(id="page.relic_share.own_address",
             english="Address of the page",
             note="Label of the page's address, beside a button that copies it. No public link."),
    Template(id="page.relic_share.people_in_chat",
             english=("{names} can open it at this address after signing in. {bot_name} sends it to your chat "
                      "as well."),
             note="Under that address. {names} lists people and groups, {bot_name} is the assistant's name.",
             safety=True),
    Template(id="page.relic_share.people_here",
             english="{names} can open it at this address after signing in. Copy it now.",
             note="Under that address, when it could not be sent to a chat as well. {names} lists people and groups.",
             safety=True),
    Template(id="page.relic_share.stop_help",
             english="To stop sharing, use the web app, under Files > Relics, or ask {bot_name}.",
             note=("'Files > Relics' names a page of the app, which is in English; keep it. "
                   "{bot_name} is the assistant's name."),
             protected=("Files > Relics",)),
    Template(id="page.relic_share.cancelled_heading", english="Link cancelled",
             note="Heading once the user cancelled the one-use link."),
    Template(id="page.relic_share.cancelled_body", english="Nothing was shared. You can close this page.",
             note="Body once the user cancelled the one-use link.", safety=True),
    Template(id="page.relic_share.changed_heading", english="The page has changed",
             note="Heading when the page was saved again after this one-use link was made."),
    Template(id="page.relic_share.changed_body",
             english=("It is no longer the version this link was made for, so nothing was shared. "
                      "Ask {bot_name} for a new link."),
             note="{bot_name} is the assistant's name.", safety=True),
    Template(id="page.relic_share.nobody_heading",
             english="Nobody left to share it with",
             note="Heading when none of the people the one-use link names can be given access any more."),
    Template(id="page.relic_share.nobody_body",
             english=("The people and groups this link names can no longer be given access, so nothing was shared. "
                      "Ask {bot_name} for a new link."),
             note="{bot_name} is the assistant's name.", safety=True),
    Template(id="page.relic_share.dead_heading", english="This link has expired or was already used",
             note="Heading for a one-use link that can no longer be used."),
    Template(id="page.relic_share.dead_body", english="Ask {bot_name} for a new one.",
             note="{bot_name} is the assistant's name; 'one' is a new link."),
    Template(id="page.relic_share.other_account_heading", english="This link belongs to another account",
             note="Heading when the reader is signed in as somebody else."),
    Template(id="page.relic_share.other_account_body",
             english="Sign out first, or open the link where you are not signed in.",
             note="What to do when the reader is signed in as somebody else."),
    Template(id="page.relic_share.interrupted_heading", english="This page was interrupted",
             note="Heading when the answer could not be checked, such as an expired page session."),
    Template(id="page.relic_share.open_again", english="Nothing was shared. Open the link again and try again.",
             note="Body under that heading, and for an unexpected failure after the button.", safety=True),
    Template(id="page.relic_share.open_link_again", english="Open the link again",
             note="Button that loads the page again."),
    Template(id="page.relic_share.try_again", english="Try again",
             note="Button that loads the page again."),
    Template(id="page.relic_share.unreachable_heading", english="Couldn’t reach {bot_name}",
             note="Heading when the page could not reach the server. {bot_name} is the assistant's name."),
    Template(id="page.relic_share.unreachable_body", english="Check the connection and try again.",
             note="Body when the page could not load."),
    Template(id="page.relic_share.unreachable_answered",
             english="The page may be shared already. Open the link again to see whether it still works.",
             note="Body when the answer to a button was lost on the way.", safety=True),
    Template(id="page.relic_share.error_heading", english="Something went wrong",
             note="Heading for an unexpected failure."),
    Template(id="page.relic_share.error_body", english="Try again in a moment.",
             note="Body for an unexpected failure while loading."),
    # What a relic is shared as (`relics/ShareChoices.svelte`), which Files > Relics draws too.
    Template(id="page.relic_choices.preview", english="Open the page",
             note="Link that opens the page, to look at before sharing it."),
    Template(id="page.relic_choices.source", english="View source",
             note="Link that shows the page's HTML as text."),
    Template(id="page.relic_choices.anyone",
             english="Anyone with the link can open it. What you saved in the page is not shared.",
             note="What sharing means. The second sentence is about entries the user made in the page.", safety=True),
    Template(id="page.relic_choices.version", english="What is shared",
             note="Label of the choice between the two options below."),
    Template(id="page.relic_choices.version_this", english="This version",
             note="Option: other people keep seeing the page as it is now."),
    Template(id="page.relic_choices.version_later", english="This and later versions",
             note="Option: other people also see every later version of the page."),
    Template(id="page.relic_choices.this_help",
             english="Later versions stay private until you share the page again.",
             note="Under the option 'This version'.", safety=True),
    Template(id="page.relic_choices.later_help",
             english="Whatever {bot_name} saves here later is visible to everyone who can open it.",
             note="Under the option 'This and later versions'. {bot_name} is the assistant's name.", safety=True),
    Template(id="page.relic_choices.duration", english="For how long",
             note="Label of the choice between 7 days, 30 days and until it is stopped."),
    Template(id="page.relic_choices.days_7", english="7 days", note="Option: the shared link works for a week."),
    Template(id="page.relic_choices.days_30", english="30 days", note="Option: the shared link works for 30 days."),
    Template(id="page.relic_choices.days_none", english="Until I stop it",
             note="Option: the shared link works until the user ends it."),
    # The Google connect link's page (`GoogleLink.svelte`).
    Template(id="page.google.heading", english="Connect Google",
             note="Heading of a page that connects the user's Google account."),
    Template(id="page.google.cancelled_heading", english="Link cancelled",
             note="Heading once the user cancelled the one-use link."),
    Template(id="page.google.cancelled_body", english="Nothing was connected. You can close this page.",
             note="Body once the user cancelled the one-use link.", safety=True),
    Template(id="page.google.unavailable_heading", english="Google isn’t set up here",
             note="Heading when the server has no Google sign-in configured."),
    Template(id="page.google.unavailable_body",
             english=("Ask whoever runs {bot_name} to set up Google Workspace. "
                      "This link still works until it expires."),
             note="{bot_name} is the assistant's name. Google Workspace is a product name.",
             protected=("Google Workspace",)),
    Template(id="page.google.no_services_heading", english="Choose Google services first",
             note="Heading when the user has chosen no Google services to connect."),
    Template(id="page.google.no_services_body",
             english=("No Google services are selected for this account. "
                      "Choose them in Settings, Connections, then open this link again."),
             note="'Settings, Connections' names a page of the app, which is in English; keep it.",
             protected=("Settings, Connections",)),
    Template(id="page.google.google_unreachable_heading", english="Google couldn’t be reached",
             note="Heading when the server could not reach Google."),
    Template(id="page.google.google_unreachable_body",
             english="Nothing was connected. Try this link again in a minute.",
             note="Body when the server could not reach Google.", safety=True),
    Template(id="page.google.open_link_again", english="Open the link again",
             note="Button that loads the page again."),
    Template(id="page.google.dead_heading", english="This link has expired or was already used",
             note="Heading for a one-use link that can no longer be used."),
    Template(id="page.google.dead_body", english="Ask {bot_name} for a new one.",
             note="{bot_name} is the assistant's name; 'one' is a new link."),
    Template(id="page.google.other_account_heading", english="This link belongs to another account",
             note="Heading when the reader is signed in as somebody else."),
    Template(id="page.google.other_account_body",
             english="Sign out first, or open the link where you are not signed in.",
             note="What to do when the reader is signed in as somebody else."),
    Template(id="page.google.expired_heading", english="This form expired",
             note="Heading when the page's security token ran out."),
    Template(id="page.google.interrupted_heading", english="This form was interrupted",
             note="Heading when the page's request was refused before it was read."),
    Template(id="page.google.connect_again",
             english="Nothing was connected. Open the link again and try again.",
             note="Body under those headings, and for an unexpected failure after Continue.",
             safety=True),
    Template(id="page.google.unreachable_heading", english="Couldn’t reach {bot_name}",
             note="Heading when the page could not reach the server. {bot_name} is the assistant's name."),
    Template(id="page.google.unreachable_answered",
             english="The link may already be used. Open it again to see whether it still works.",
             note="Body when the answer to Continue or Cancel was lost on the way.", safety=True),
    Template(id="page.google.unreachable_body", english="Check the connection and try again.",
             note="Body when the page could not load."),
    Template(id="page.google.try_again", english="Try again",
             note="Button that loads the page again."),
    Template(id="page.google.error_heading", english="Something went wrong",
             note="Heading for an unexpected failure."),
    Template(id="page.google.error_body", english="Try again in a moment.",
             note="Body for an unexpected failure while loading."),
    Template(id="page.google.account", english="Account",
             note="Label beside the name of the user the Google account is connected to."),
    Template(id="page.google.expires", english="Link expires",
             note="Label beside the time the one-use link stops working."),
    Template(id="page.google.help",
             english=("Google asks you to sign in and approve this access. "
                      "The Google account you approve is connected to {account} in {bot_name}."),
             note="{account} is the user's name in the assistant, {bot_name} the assistant's name.",
             safety=True),
    Template(id="page.google.continue", english="Continue to Google",
             note="Button that opens Google's sign-in and approval page.", safety=True),
    Template(id="page.google.opening", english="Opening Google…",
             note="Button text while the browser leaves for Google."),
    Template(id="page.google.continuing", english="Continuing…",
             note="Button text while the server prepares Google's page."),
    Template(id="page.google.cancelling", english="Cancelling…",
             note="Button text while the link is being cancelled."),
    Template(id="page.google.cancel_link", english="Cancel this link",
             note="Button that cancels the one-use link without connecting anything.", safety=True),
    # The `/secret` route's own states (`routes/(public)/secret/+page.svelte`),
    # shown before anyone knows which link it is or whose.
    Template(id="page.secret_route.dead_heading", english="This link has expired or was already used",
             note="Heading for a one-use link that can no longer be used."),
    Template(id="page.secret_route.dead_body", english="Ask {bot_name} for a new one.",
             note="{bot_name} is the assistant's name; 'one' is a new link."),
    Template(id="page.secret_route.unreachable_heading", english="Couldn’t reach {bot_name}",
             note="Heading when the page could not reach the server. {bot_name} is the assistant's name."),
    Template(id="page.secret_route.unreachable_body", english="Check the connection and try again.",
             note="Body when the page could not load."),
    Template(id="page.secret_route.error_heading", english="Something went wrong",
             note="Heading for an unexpected failure."),
    Template(id="page.secret_route.error_body", english="Try again in a moment.",
             note="Body for an unexpected failure while loading."),
    Template(id="page.secret_route.try_again", english="Try again",
             note="Button that loads the page again."),
    # The signed-out page a scheduled job's approval link opens (`JobApprovalLink.svelte`),
    # and the job's text as it draws it (`JobText.svelte`, `HiddenCharactersNotice.svelte`,
    # which Settings draws in English).
    Template(id="page.job_approval.pending_heading", english="A scheduled job asks for network access",
             note="Heading of a web page showing one scheduled job that waits for its owner to approve "
                  "or deny the network access it asked for."),
    Template(id="page.job_approval.job", english="Job", note="Label of the job's name."),
    Template(id="page.job_approval.schedule", english="Schedule",
             note="Label of the job's schedule, shown as a cron expression."),
    Template(id="page.job_approval.next_run", english="Next run", note="Label of when the job runs next."),
    Template(id="page.job_approval.asks_for", english="It asks for",
             note="Small heading over the list of what the job asks to reach."),
    Template(id="page.job_approval.access_open", english="Full access",
             note="In that list: the job asks to reach any address on the internet with everything it holds.",
             safety=True),
    Template(id="page.job_approval.access_public", english="Public access",
             note="In that list: the job asks to read public web pages, holding none of its owner's data.",
             safety=True),
    Template(id="page.job_approval.kind_skill", english="Skill",
             note="In that list: a small tag before an entry that names one of the assistant's skills."),
    Template(id="page.job_approval.kind_host", english="Host",
             note="In that list: a small tag before an entry that names an internet address."),
    Template(id="page.job_approval.unbounded",
             english=("With {skills}, it can send what it holds to any host a page or a command names, "
                      "and no host list applies."),
             note="Warning under that list. {skills} is a comma-separated list of skill names.",
             safety=True),
    Template(id="page.job_approval.reach_open",
             english=("Full access is unbounded. This text runs with your browser profile and every skill, "
                      "and can send what it reads to any public host."),
             note="Warning when the job asks for full access. 'This text' is the job's instructions.",
             safety=True),
    Template(id="page.job_approval.reach_public",
             english=("With public access it runs with open web and nothing private: no memory, no files, "
                      "no credentials and no room notes."),
             note="Note when the job asks for public access.", safety=True),
    Template(id="page.job_approval.text_heading", english="What it runs",
             note="Small heading over the job's instructions."),
    Template(id="page.job_approval.text_caption",
             english=("Approving grants everything listed above to this exact text. "
                      "Editing the text drops the approval."),
             note="Caption under that heading.", safety=True),
    Template(id="page.job_approval.approve_all", english="Approve all",
             note="Button that approves everything the job asked for.", safety=True),
    Template(id="page.job_approval.deny_all", english="Deny all",
             note="Button that denies everything the job asked for.", safety=True),
    Template(id="page.job_approval.approving", english="Approving…",
             note="Button text while the approval is sent."),
    Template(id="page.job_approval.denying", english="Denying…", note="Button text while the denial is sent."),
    Template(id="page.job_approval.expires", english="This link works once, until {expires}.",
             note="Under the buttons. {expires} is a day and time."),
    Template(id="page.job_approval.settings_link", english="Decide each request on its own in Settings",
             note="Link to the job's page in the web app's Settings, for a reader who is signed in."),
    Template(id="page.job_approval.approved_heading", english="Network access approved",
             note="Page heading after the reader approved everything.", safety=True),
    Template(id="page.job_approval.approved_body", english="“{job}” may now use what it asked for.",
             note="Under that heading. {job} is the job's name.", safety=True),
    Template(id="page.job_approval.denied_heading", english="Requests denied",
             note="Page heading after the reader denied everything.", safety=True),
    Template(id="page.job_approval.denied_body",
             english="“{job}” runs without what it asked for. Nothing was approved.",
             note="Under that heading. {job} is the job's name.", safety=True),
    Template(id="page.job_approval.close_page", english="You can close this page.",
             note="Second line after an answer."),
    Template(id="page.job_approval.decided_heading", english="Nothing left to approve",
             note="Page heading when everything the job asked for was already approved or denied.",
             safety=True),
    Template(id="page.job_approval.decided_body",
             english="Its requests were already approved or denied. There is nothing more to do here.",
             note="Under that heading, when the page was opened.", safety=True),
    Template(id="page.job_approval.decided_answered",
             english=("Its requests were answered somewhere else before this answer arrived. "
                      "Nothing was changed here."),
             note="Under that heading, after the reader pressed Approve all or Deny all.", safety=True),
    Template(id="page.job_approval.dead_heading", english="This link can’t be used",
             note="Page heading when the link was already used, has expired or was replaced."),
    Template(id="page.job_approval.dead_body",
             english="It was already used, it has expired, or the job changed since it was sent.",
             note="Under that heading."),
    Template(id="page.job_approval.dead_after",
             english=("If the job is still waiting, decide it from the notification bell or in Settings, "
                      "under Scheduled jobs."),
             note="Second line under that heading: the other places the job can be decided."),
    Template(id="page.job_approval.other_account_heading", english="This link belongs to another account",
             note="Page heading when the reader is signed in as a different user than the link was made for."),
    Template(id="page.job_approval.other_account_body",
             english="Sign out first, or open the link where you are not signed in.",
             note="Under that heading."),
    Template(id="page.job_approval.changed_heading", english="This job changed",
             note="Page heading when the job's requests or instructions changed after the page showed them.",
             safety=True),
    Template(id="page.job_approval.changed_body",
             english=("Its requests or its text changed after this link was sent, "
                      "so nothing was approved or denied. Decide what it asks now in "
                      "Settings, under Scheduled jobs."),
             note="Under that heading.", safety=True),
    Template(id="page.job_approval.refused_heading", english="Nothing was approved",
             note="Page heading when the server refused one of the requests.", safety=True),
    Template(id="page.job_approval.refused_body",
             english="One of its requests is not one this deployment allows.",
             note="Under that heading, when the server gave no reason of its own.", safety=True),
    Template(id="page.job_approval.refused_after",
             english=("Nothing was denied either, and this link still works. "
                      "Decide each request on its own in Settings, under Scheduled jobs."),
             note="Second line under that heading.", safety=True),
    Template(id="page.job_approval.interrupted_heading", english="This page was interrupted",
             note="Page heading when the answer could not be checked, such as an expired page session."),
    Template(id="page.job_approval.interrupted_body",
             english="Nothing was approved or denied. Read the job again and answer from there.",
             note="Under that heading.", safety=True),
    Template(id="page.job_approval.read_again", english="Read it again",
             note="Button that loads the job again."),
    Template(id="page.job_approval.try_again", english="Try again", note="Button that loads the page again."),
    Template(id="page.job_approval.unreachable_heading", english="Couldn’t reach {bot_name}",
             note="Heading when the page could not reach the server. {bot_name} is the assistant's name."),
    Template(id="page.job_approval.unreachable_body", english="Check the connection and try again.",
             note="Body when the page could not load."),
    Template(id="page.job_approval.unreachable_answered",
             english="The answer may not have arrived. Read the job again to see whether it is still waiting.",
             note="Body when an answer was sent but no reply came back.", safety=True),
    Template(id="page.job_approval.error_heading", english="Something went wrong",
             note="Heading for an unexpected failure."),
    Template(id="page.job_approval.error_body", english="Try again in a moment.",
             note="Body for an unexpected failure while loading."),
    Template(id="page.job_approval.error_answered",
             english="Read the job again to see whether it is still waiting.",
             note="Body for an unexpected failure after an answer was sent."),
    Template(id="page.job_text.label_precheck", english="Runs first",
             note="Small label over a command the job runs before its instructions."),
    Template(id="page.job_text.label_prompt", english="Prompt",
             note="Small label over the job's instructions, written in plain language."),
    Template(id="page.job_text.label_command", english="Command",
             note="Small label over a shell command the job runs."),
    Template(id="page.job_text.label_skill", english="Skill",
             note="Small label over the skill the job runs and its arguments."),
    Template(id="page.job_text.precheck",
             english="Runs this first, and runs the prompt only when it finds something:",
             note="Line above a command the job runs before its instructions."),
    Template(id="page.job_text.publishes",
             english="Publishes its answer to shared content other users’ briefings can read, as {name}.",
             note="{name} is the name it publishes under, shown as code.", safety=True),
    Template(id="page.job_text.publishes_trusted",
             english=("Publishes its answer to shared content other users’ briefings can read, "
                      "as {name}, marked trusted."),
             note="As the line before, marked trusted for the readers. {name} is shown as code.",
             safety=True),
    Template(id="page.job_text.send_mail_policy",
             english="Asks that its mail follow your Sending mail setting while it runs limited.",
             note="'Sending mail' is the name of a setting.", safety=True),
    Template(id="page.job_text.correspondent",
             english=("Answers mail as a correspondent: no memory, files or notes; "
                      "only the message that triggered it."),
             note="How the job answers the mail it is triggered by.", safety=True),
    Template(id="page.job_text.owner",
             english="Answers mail with your full context loaded, including your memory and files.",
             note="How the job answers the mail it is triggered by.", safety=True),
    Template(id="page.hidden_characters.notice",
             english=("This text holds characters a browser does not draw. Where it is shown here they are "
                      "spelled out as {example}, and the job reads them as part of its text."),
             note="Warning above the job's instructions. {example} is a code sample of the spelled-out form.",
             safety=True),
    Template(id="page.hidden_characters.diff_only",
             english="The changes above may not include them: choose the access below to read the whole text.",
             note="Added to that warning under a list of changed lines."),
)

# The `_PAGE_PREFIXES` key for the `/secret` route's own states: what an answer
# that knows no user carries when the link's language hint names a listed one.
SECRET_ROUTE = "secret_route"

# The templates a signed-out page's answers carry, by the secret link's intent
# (and `SECRET_ROUTE`): each id with one of these prefixes, in registry order.
_PAGE_PREFIXES: dict[str, tuple[str, ...]] = {
    "draft_review": ("page.draft_review.", "page.draft_card.", "page.hold_reason.", "page.public."),
    "credential": ("page.secret.", "page.public."),
    "google_connect": ("page.google.", "page.public."),
    "relic_device": ("page.relic_device.", "page.public."),
    "relic_share": ("page.relic_share.", "page.relic_choices.", "page.public."),
    "job_approval": ("page.job_approval.", "page.job_text.", "page.hidden_characters.", "page.public."),
    SECRET_ROUTE: ("page.secret_route.", "page.public."),
}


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


def page_ids(intent: str) -> tuple[str, ...]:
    """The template ids the signed-out page for a secret link of ``intent`` words itself with.

    Empty for an intent whose page is not translated yet, which then reads as English.
    """
    prefixes = _PAGE_PREFIXES.get(intent, ())
    return tuple(template_id for template_id in TEMPLATES if template_id.startswith(prefixes)) if prefixes else ()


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
