"""The mail providers setup and the admin page offer, as data.

One frozen record per provider: where its IMAP and SMTP servers are, what it
says it can do, and what has to be done there first. Choosing one fills the
connection fields in and nothing else: the poller and the send path read
`[email] imap_host` and the rest, never `[email] provider`, so a server that
was renamed is corrected in one field.

A value the provider's own documentation does not give is left out, and a
capability it does not document is ``unknown``. Prices are left to the
provider's page. No provider has code of its own. Standard library only:
`config.py` imports the ids.

``web/src/lib/mail/mailProviders.fixture.json`` is :func:`as_dicts` for the
mock server and the frontend's tests, held by ``tests/test_mail_providers.py``.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

YES, NO, UNKNOWN = "yes", "no", "unknown"

#: What a connection field holds while nobody has answered it.
UNSET: dict[str, object] = {
    "imap_host": "", "imap_port": 993, "smtp_host": "", "smtp_port": 587, "authserv_id": "",
}


@dataclass(frozen=True)
class Step:
    """One thing to do at the provider before Istota can use the mailbox."""

    id: str  # domain, dns, mailbox, search, spam, catch_all or send_as
    text: str
    link: str = ""
    catchall_only: bool = False


@dataclass(frozen=True)
class MailProvider:
    id: str  # "" is Other, which every install without the setting has
    name: str
    steps: tuple[Step, ...]
    imap_host: str | None = None
    imap_port: int | None = None
    imap_security: str | None = None
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_security: str | None = None
    authserv_id: str | None = None
    #: The hosts a domain's MX points at here, preferred first.
    mx_names: tuple[str, ...] = ()
    #: Where its server writes the envelope recipient; empty when not documented.
    recipient_headers: tuple[str, ...] = ()
    catch_all: str = UNKNOWN
    subdomain: str = UNKNOWN
    send_as: str = UNKNOWN
    #: False where the domain is the provider's own.
    own_domain: bool = True
    caveats: tuple[str, ...] = ()
    website: str = ""


_SPAM = (
    "Turn off sorting into a spam folder for this mailbox where you can. Istota reads one "
    "folder, so when an expected mail is missing, look in the spam folder first."
)


PROVIDERS: tuple[MailProvider, ...] = (
    MailProvider(
        id="self_hosted",
        name="Self-hosted (Stalwart or another server)",
        catch_all=YES,
        subdomain=YES,
        caveats=("You run the server, its DNS records and its deliverability.",),
        website="https://stalw.art/",
        steps=(
            Step("domain", "Add the domain to your server. In Stalwart: Management, Domains.",
                 "https://stalw.art/docs/email/domains/"),
            Step("dns", "Publish its MX, SPF, DKIM and DMARC records. Stalwart lists them in the domain's zone file.",
                 "https://stalw.art/docs/server/dns/records/"),
            Step("mailbox", "Create one account for the bot, with a password or an app password for IMAP and SMTP.",
                 "https://stalw.art/docs/auth/accounts/user/"),
            Step("search", "Let its search read mail headers, or the bot does not list every reply to its own mail. "
                 "In Stalwart: Search, Email Indexing, add Email Headers to the fields to index. It counts for mail "
                 "that arrives afterwards."),
            Step("spam", _SPAM),
            Step("catch_all", "Deliver every other address at the domain to that account. In Stalwart: set the "
                 "domain's catch-all address to the bot's.",
                 "https://stalw.art/docs/email/addresses/#catch-all-address", True),
            Step("send_as", "Let that account send as other addresses at the domain. Stalwart's mustMatchSender, "
                 "on by default, checks the envelope sender only, so another From address should be accepted. "
                 "Changing the envelope sender too needs that check relaxed for the bot's account.",
                 "https://stalw.art/docs/mta/inbound/auth/", True),
        ),
    ),
    MailProvider(
        id="purelymail",
        name="Purelymail",
        imap_host="imap.purelymail.com", imap_port=993, imap_security="tls",
        smtp_host="smtp.purelymail.com", smtp_port=465, smtp_security="tls",
        mx_names=("mailserver.purelymail.com",),
        catch_all=YES,
        caveats=(
            "Sends about 3,000 messages a day to addresses outside your account.",
            "Its FAQ says a subdomain works like any other domain. It does not say whether that "
            "holds while the parent domain has its mail elsewhere.",
        ),
        website="https://purelymail.com/pricing",
        steps=(
            Step("domain", "Add the domain with Add New Domain, and publish the ownership TXT record it shows.",
                 "https://purelymail.com/docs/domainDocs"),
            Step("dns", "Publish the MX, SPF, DKIM and DMARC records from the same page. For a subdomain, enter "
                 "the subdomain wherever it says to leave the host empty.",
                 "https://purelymail.com/docs/faq#subdomains"),
            Step("mailbox", "Create one user for the bot on the Users page. With two-factor authentication on, "
                 "create an app password for it.",
                 "https://purelymail.com/docs/users"),
            Step("spam", _SPAM, "https://purelymail.com/docs/spamFiltering"),
            Step("catch_all", "On the Routing page, add a rule for the domain that matches any address except "
                 "valid user address and delivers to the bot's user.",
                 "https://purelymail.com/docs/routing", True),
            Step("send_as", "Purelymail does not document whether a user may send as other addresses.",
                 catchall_only=True),
        ),
    ),
    MailProvider(
        id="migadu",
        name="Migadu",
        imap_host="imap.migadu.com", imap_port=993, imap_security="tls",
        smtp_host="smtp.migadu.com", smtp_port=465, smtp_security="tls",
        mx_names=("aspmx1.migadu.com", "aspmx2.migadu.com"),
        catch_all=YES,
        send_as=YES,
        caveats=(
            "Daily limits cover the whole account, incoming mail too: 200 in and 20 out on the Micro "
            "plan, 1,000 in and 100 out on Mini. Spam to a catch-all uses up the incoming limit.",
        ),
        website="https://www.migadu.com/pricing/",
        steps=(
            Step("domain", "Add the domain in the Migadu admin panel and prove that it is yours.",
                 "https://www.migadu.com/guides/"),
            Step("dns", "Publish the MX, SPF, DKIM and DMARC records from the domain's DNS setup instructions "
                 "in the admin panel.",
                 "https://www.migadu.com/guides/"),
            Step("mailbox", "Create one mailbox for the bot. Its password works for IMAP and SMTP.",
                 "https://www.migadu.com/guides/"),
            Step("spam", _SPAM),
            Step("catch_all", "Open the catchall setting in the domain's submenu and enter the bot's mailbox.",
                 "https://www.migadu.com/guides/catchall/", True),
            Step("send_as", "Turn on Wildcard Sending for the bot's mailbox.",
                 "https://www.migadu.com/guides/wildcard/", True),
        ),
    ),
    MailProvider(
        id="fastmail",
        name="Fastmail",
        imap_host="imap.fastmail.com", imap_port=993, imap_security="tls",
        smtp_host="smtp.fastmail.com", smtp_port=465, smtp_security="tls",
        mx_names=("in1-smtp.messagingengine.com", "in2-smtp.messagingengine.com"),
        catch_all=YES,
        caveats=("Needs a plan with custom domains and app access. The Basic plan has neither.",),
        website="https://www.fastmail.com/pricing/",
        steps=(
            Step("domain", "Add the domain under Settings, Domains, with Use a domain you already own.",
                 "https://www.fastmail.com/help/articles/360058753394/"),
            Step("dns", "Publish the MX, SPF, DKIM and DMARC records it lists.",
                 "https://www.fastmail.com/help/articles/1500000280261/"),
            Step("mailbox", "Use one Fastmail user for the bot, with its address at the domain. Create an app "
                 "password with mail access under Settings, Privacy & Security.",
                 "https://www.fastmail.com/help/articles/360058752854/"),
            Step("spam", "Set the protection level to Off under Settings, Filters & rules, Spam protection. "
                 "Istota reads one folder, so when an expected mail is missing, look in the spam folder first.",
                 "https://www.fastmail.com/help/articles/1500000278142/"),
            Step("catch_all", "Create an alias with an asterisk (*) as its name at the domain, delivering to "
                 "the bot's user.",
                 "https://www.fastmail.com/help/articles/1500000277942/", True),
            Step("send_as", "Fastmail documents sending from a catch-all alias in its web composer, not over SMTP.",
                 "https://www.fastmail.com/help/articles/1500000277942/", True),
        ),
    ),
    MailProvider(
        id="google_workspace",
        name="Google Workspace",
        imap_host="imap.gmail.com", imap_port=993, imap_security="tls",
        smtp_host="smtp.gmail.com", smtp_port=465, smtp_security="tls",
        authserv_id="mx.google.com",
        mx_names=("smtp.google.com",),
        catch_all=YES,
        caveats=(
            "Istota signs in with an app password, which needs 2-Step Verification on the bot's "
            "account. An organization can turn app passwords off.",
        ),
        website="https://workspace.google.com/pricing",
        steps=(
            Step("domain", "Add the domain in the Admin console and verify it.",
                 "https://support.google.com/a/answer/60216"),
            Step("dns", "Publish the MX record, smtp.google.com, and set up SPF, DKIM and DMARC.",
                 "https://support.google.com/a/answer/174125"),
            Step("mailbox", "Add a user for the bot, turn on 2-Step Verification for it, and create an app password.",
                 "https://support.google.com/accounts/answer/185833"),
            Step("spam", _SPAM),
            Step("catch_all", "In the Admin console, under Apps, Google Workspace, Gmail, Routing, add a routing "
                 "rule for inactive and unrecognized accounts that replaces the recipient with the bot's address.",
                 "https://support.google.com/a/answer/12943537", True),
            Step("send_as", "Not checked for this list: whether Gmail keeps another From address sent over SMTP.",
                 catchall_only=True),
        ),
    ),
    MailProvider(
        id="gmail",
        name="Gmail (a personal account)",
        imap_host="imap.gmail.com", imap_port=993, imap_security="tls",
        smtp_host="smtp.gmail.com", smtp_port=465, smtp_security="tls",
        authserv_id="mx.google.com",
        catch_all=NO,
        subdomain=NO,
        send_as=NO,
        own_domain=False,
        caveats=(
            "The domain is Google's, so catch-all mode is not possible. Users get plus addresses, "
            "like bot+name@gmail.com.",
        ),
        website="https://support.google.com/mail/answer/7126229",
        steps=(
            Step("mailbox", "Create a Google account for the bot alone, turn on 2-Step Verification, and create "
                 "an app password.",
                 "https://support.google.com/accounts/answer/185833"),
            Step("spam", _SPAM),
        ),
    ),
    MailProvider(
        id="",
        name="Other",
        steps=(
            Step("domain", "Add the domain at your provider and prove that it is yours."),
            Step("dns", "Point the domain's MX at the provider, and publish the SPF, DKIM and DMARC records it gives you."),
            Step("mailbox", "Create one mailbox for the bot, and a password for it that IMAP and SMTP accept."),
            Step("spam", _SPAM),
            Step("catch_all", "Send every other address at the domain to that mailbox.", catchall_only=True),
            Step("send_as", "Let that mailbox send as other addresses at the domain, if the provider has a setting for it.",
                 catchall_only=True),
        ),
    ),
)

PROVIDER_IDS: tuple[str, ...] = tuple(provider.id for provider in PROVIDERS)

#: How a command line spells the provider whose id is empty.
OTHER = "other"
CLI_IDS: tuple[str, ...] = tuple(provider_id or OTHER for provider_id in PROVIDER_IDS)


def get_provider(provider_id: str) -> MailProvider | None:
    """The record for an ``[email] provider`` value; None for one this release does not know."""
    for provider in PROVIDERS:
        if provider.id == provider_id:
            return provider
    return None


def as_dicts() -> list[dict]:
    """Every record as JSON values, for a page."""
    return [
        {
            **dataclasses.asdict(provider),
            "steps": [dataclasses.asdict(step) for step in provider.steps],
            "mx_names": list(provider.mx_names),
            "recipient_headers": list(provider.recipient_headers),
            "caveats": list(provider.caveats),
        }
        for provider in PROVIDERS
    ]


def fields_after_choice(previous_id: str, chosen_id: str, current: Mapping[str, object]) -> dict[str, object]:
    """The connection fields once ``chosen_id`` is picked in place of ``previous_id``.

    A field the new record has takes its value. One it lacks is emptied when it
    still holds the previous provider's, and otherwise left as typed. The pages
    do the same in ``web/src/lib/mail/mailProviders.ts``.
    """
    fields = {name: current.get(name, unset) for name, unset in UNSET.items()}
    if previous_id == chosen_id:
        return fields
    previous, chosen = get_provider(previous_id), get_provider(chosen_id)
    for name, unset in UNSET.items():
        value = getattr(chosen, name) if chosen else None
        if value is not None:
            fields[name] = value
        elif previous and getattr(previous, name) not in (None, "") and fields[name] == getattr(previous, name):
            fields[name] = unset
    return fields


def mx_matches(provider: MailProvider, exchanges: Iterable[str]) -> bool:
    """Whether a domain's MX hosts are this provider's.

    Compared by the provider's own domain, since one runs several hosts:
    Fastmail has regional ones, and Google's older names still work.
    """
    owners = {".".join(name.split(".")[-2:]) for name in provider.mx_names}
    return any(".".join(exchange.lower().rstrip(".").split(".")[-2:]) in owners for exchange in exchanges)
