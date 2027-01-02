"""Configuration loading for istota."""

import base64
import binascii
import copy
import dataclasses
import functools
import ipaddress
import json
import logging
import math
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field, replace as _dc_replace
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Iterator, Mapping
from urllib.parse import urlsplit

import tomli

from .config_mapper import (
    Hook,
    _KEEP,
    _warn,
    apply_section,
    Value,
    coerce_float,
    coerce_int,
    coerce_str,
    coerce_str_list,
    key_path,
    report_problem,
    report_unknown,
)
from istota.devbox.exec_protocol import (
    DEFAULT_DISK_LIMIT,
    DEFAULT_DISK_MIN_FREE,
    disk_amount_bytes,
)
from istota.llm.providers import (
    BUILTIN_PROVIDERS,
    CLI_AUTH_MODES,
    COMPAT_TABLE_KEYS,
    PROVIDER_KINDS,
    implied_provider_id,
    is_provider_id,
    provider_headers_variable,
    provider_key_variable,
)
from istota.llm.types import (
    PROMPT_CACHE_TTLS,
    REASONING_REPLAY_MODES,
    STRICT_TOOL_SCHEMA_MODES,
)
from istota.lib.local_models import SPEECH_MODELS, parse_speech_model
from istota.lib.timezones import is_valid_timezone
from istota.mail.outbound_policy import (
    VALID_POLICIES as OUTBOUND_APPROVAL_POLICIES,
    below_floor as below_outbound_floor,
)
from istota.mail.providers import PROVIDER_IDS as MAIL_PROVIDER_IDS
from istota.sandbox.forge_cli import FORGES
from istota.sandbox.net_guard import is_listed, is_wildcard_host, normal_host
from istota.sandbox.user_scope import paths_overlap, scoped_user_dir
from istota.sandbox.vpn_route import ALL_HOSTS, DEFAULT_EXIT, DIRECT_MARK, MAX_EXIT_RELAYS, Place, VpnRoute
from istota.webui.map_basemap import provider_names as map_provider_names

if TYPE_CHECKING:
    import sqlite3

logger = logging.getLogger("istota.config")


def is_trust_pattern(entry: str) -> bool:
    """Whether a `trusted_email_senders` entry matches many addresses rather
    than naming one."""
    return any(char in entry for char in "*?[")


@dataclass
class LoggingConfig:
    """Logging configuration."""
    level: str = "INFO"           # INFO or DEBUG
    output: str = "console"       # console, file, or both
    file: str = ""                # log file path
    rotate: bool = True           # enable rotation
    max_size_mb: int = 10         # max file size before rotation
    backup_count: int = 5         # rotated files to keep


NEXTCLOUD_SHARING_LEVELS = ("off", "readonly", "full")
"""Access levels for a calendar or address book shared with the bot, narrowest first."""


@dataclass
class NextcloudSharingConfig:
    """`[nextcloud.sharing]`: the highest level the Connections card may grant.

    It bounds raising a share only. Lowering or removing one is always allowed,
    so a ceiling never hides a grant the user can no longer take back.
    """

    calendars: str = "full"
    contacts: str = "full"


@dataclass
class NextcloudConfig:
    url: str = ""
    username: str = ""
    app_password: str = ""
    #: Default expiry applied by `nextcloud share link`. A handed-out link
    #: that never expires is the thing worth avoiding; 0 opts out.
    share_default_expire_days: int = 14
    #: Where the daemon's storage root sits inside the bot account's own
    #: Nextcloud file tree. Empty on bare metal, where they are the same
    #: directory: the rclone remote points at `remote.php/dav/files/<bot>/` and
    #: is mounted at `workspace_path`, so `/Users/alice` on disk is
    #: `/Users/alice` over DAV. On the Docker shape `/mnt/shared` is an ordinary
    #: volume that Nextcloud serves through a `files_external` mount, so the
    #: same directory is `/<mount point>/Users/alice` to the bot and every
    #: request that skips the POSIX mount 404s without this.
    #:
    #: Applied in the request layer (`nextcloud/_http.py`), never to
    #: `storage.BOT_USER_BASE` — `_get_mount_path` builds on-disk paths from
    #: the same helper — and never inside `resolve_scoped_path`, which is the
    #: confinement boundary and keeps speaking logical `/Users/{uid}` paths.
    dav_prefix: str = ""
    #: Whether `ensure_user_directories_v2` shares the bot workspace back to
    #: the user over OCS on every boot. True on bare metal, where that share is
    #: how the user gets the directory at all. The Docker shape sets it false:
    #: `provision-nc.sh` already gives the user a `files_external` mount over
    #: the very same directory, and the share would hand them a second copy of
    #: it under a different name.
    auto_share_bot_dir: bool = True
    sharing: NextcloudSharingConfig = field(default_factory=NextcloudSharingConfig)


@dataclass
class TalkSignalingConfig:
    """Inbound Talk over the standalone signaling server (the HPB).

    Five keys, one of which an operator normally sets, and **no credential** —
    that absence is the design rather than an omission. istota authenticates
    to the signaling server as its own Nextcloud user, so everything the
    connection needs is minted on demand by Talk: the HPB URL, the hello token
    and the per-room Talk session id all come from calls the bot account can
    already make. The alternative the protocol offers is an *internal client*
    authenticated with the signaling server's shared secret, which joins any
    room on the instance and is rejected for that reason; a field here holding
    that secret would also need a ``SECRET_ENV_OVERRIDES`` entry and an
    ``admin_config_view`` redaction, neither of which exists because neither is
    needed.

    ``enabled = true`` on a deployment that cannot do it **refuses to boot**,
    rather than falling back to the poller: Talk in ``internal`` signaling mode
    (no HPB registered) and the ``websockets`` library absent are both refusals,
    because a daemon that quietly polls while an operator believes push is live
    is worse than one that does not start.
    """

    # Off unless the operator has a high-performance backend. A deployment
    # without one keeps today's poll loop, which is the capability floor.
    enabled: bool = False
    # HPB base URL override. Empty is the normal case and means "read `server`
    # from Talk's own signaling settings"; an explicit value exists for a
    # deployment where the daemon must reach the HPB by a different route than
    # the one Nextcloud advertises to browsers.
    url: str = ""
    # Seconds between room reconciliations. This pass is also the safety net —
    # it compares every room's `lastMessage.id` against its stored cursor and
    # fetches only the rooms that are behind — so it bounds recovery when the
    # event stream is down, and it is the worst-case latency for the first
    # message in a brand-new room.
    room_sync_interval: int = 300
    # Reconnect backoff ceiling, seconds. The nginx ingress in front of the HPB
    # drops every connection hourly regardless of traffic, so this path is
    # exercised routinely rather than only on a fault.
    reconnect_backoff_max: int = 60
    # Consume the relayed `chat.comments` payload directly instead of
    # refetching the room. The diff this was gated on is done: measured
    # field-for-field identical on Nextcloud 34 / Talk 24.0.4, across four
    # message shapes, each read both as the bot and as the human. Still off by
    # default, because it is the only part of this design that can be wrong
    # about message *content* rather than about timing, and Talk relays a
    # comment at all only from about Talk 21 — below that every event is a bare
    # refresh, so switching this on changes nothing.
    payload_direct: bool = False


@dataclass
class TalkConfig:
    enabled: bool = True
    bot_username: str = "istota"  # istota's Nextcloud username (to filter own messages)
    # A Talk attachment the workspace does not show is fetched over WebDAV into
    # `Channels/<token>/media/<message id>/`; larger files are skipped.
    attachment_max_mb: int = 50
    # Days a fetched attachment's message directory is kept; 0 keeps them.
    attachment_retention_days: int = 30
    signaling: TalkSignalingConfig = field(default_factory=TalkSignalingConfig)


@dataclass
class EmailAliasConfig:
    """``[email.alias]``: tuning of catch-all mode, idle while ``catchall_domain`` is off."""

    # Where a mail server writes the address a message was delivered to.
    recipient_headers: list[str] = field(default_factory=lambda: [
        "X-Original-To", "X-Gm-Original-To", "Envelope-To", "Delivered-To",
    ])
    # Of 31 characters each, so 12 is about 59 bits: all that keeps a guessed
    # address from being a live one.
    local_part_length: int = 12
    max_aliases_per_user: int = 0  # those not revoked; 0 = unlimited
    max_filed_per_alias: int = 200  # the oldest goes when a new one lands
    max_filed_per_alias_per_hour: int = 30
    max_body_chars: int = 65536
    # What the mail server answers itself, lowercased. Never a user or an alias.
    reserved_local_parts: list[str] = field(default_factory=lambda: [
        "postmaster", "abuse", "hostmaster", "webmaster", "mailer-daemon",
    ])


@dataclass
class EmailConfig:
    enabled: bool = False
    # An id from `mail.providers`, "" for any other. Shown by setup, the admin
    # page and doctor; nothing connects by it.
    provider: str = ""
    # IMAP settings (for receiving)
    imap_host: str = ""
    imap_port: int = 993
    imap_user: str = ""
    imap_password: str = ""
    # SMTP settings (for sending) - defaults to IMAP credentials if empty
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    # Polling settings
    poll_folder: str = "INBOX"
    bot_email: str = ""  # bot's email address (to skip own messages)
    # Istota receives all mail for bot_email's domain, apart from what the mail
    # server keeps for itself, and nobody else has an address there. It says so
    # of this account, and names no second one.
    catchall_domain: bool = False
    # What stands before the @ of the address whose mail every user can read:
    # "shared" is shared@ the domain in catch-all mode and bot+shared@ without
    # it. Empty is no such address. See `mail.ownership.shared_mail_address`.
    shared_address: str = ""
    # Whether mail may leave from another address at that domain: "header" puts
    # it in From and keeps bot_email as the envelope sender, which the recipient
    # sees in the raw message; "full" sends as it in both. See
    # `mail.ownership.may_send_as` for whose.
    send_as: str = "off"
    alias: EmailAliasConfig = field(default_factory=EmailAliasConfig)
    signup_task_window_minutes: int = 30  # 0 files mail without minting a task
    signup_body_retention_days: int = 14
    # What an own-address claim buys. SMTP `From:` is unauthenticated, so "this
    # came from the user's own address" is a claim, not evidence (ISSUE-227).
    # Three states, weakest first:
    #
    #   off     the claim is proof. Sound only because something upstream —
    #           normally DMARC enforcement at the receiving MTA — rejected the
    #           forgery before the poller ever saw the folder.
    #   verify  the claim is proof when the receiving MTA's own stamp says so:
    #           a verified, aligned `dmarc=pass` from `authserv_id` proceeds,
    #           anything else is held for an out-of-band yes/no (ISSUE-249).
    #   gate    the claim is never proof. Every self-sent email is held.
    #
    # `off` is the default, so an install without the key keeps what it ran
    # before; whatever turns email on writes `gate` or `verify` (#1412,
    # `next_sender_match`). The legacy booleans still load, `false` as `off` and `true` as
    # `gate`. `verify` is the setting that makes the gate usable at all — `gate`
    # is noisy by construction because nothing in a plain SMTP message
    # distinguishes the user from someone claiming to be them, and the MTA's
    # verdict is the signal that finally does.
    #
    # `verify` requires `authserv_id`, and `_validate_confirm_sender_match`
    # refuses to load without it: unscoped, the verdict comes from whichever
    # header sat on top, which in the case that matters is the sender's own. A
    # gate keyed on a value the attacker writes is not a gate.
    confirm_sender_match: str = "off"
    # DMARC canary (ISSUE-228). With `confirm_sender_match` off, the default,
    # the bot treats a `From:` naming one of the user's own addresses as proof
    # that user sent the mail — sound only because something upstream rejected
    # forgeries first. This watches the receiving MTA's own Authentication-Results
    # stamp and warns when that stops holding. Monitoring, not a control: an
    # attacker who forges the topmost header silences it, and the MTA is the
    # boundary regardless.
    dmarc_canary: bool = True
    # Whether *absence* of a DMARC verdict warns. Off by default because a mail
    # path that stamps nothing would otherwise warn on every message. Turn it on
    # when the MTA is known to stamp — that is the only way the "mailbox moved to
    # a provider that does not evaluate DMARC" drift case is visible. Left out of
    # the TOML, the loader turns it on whenever `authserv_id` is set.
    dmarc_canary_warn_on_missing: bool = False
    # A plain disclosure line on every mail the bot sends into an email thread
    # room (ISSUE-605): who wrote it, for whom, and the `!<bot> off` switch.
    # Off by default: mail from the bot's address is from the bot.
    thread_disclosure_footer: bool = False
    # The receiving MTA's own authserv-id — the first field of an RFC 8601
    # Authentication-Results header, before the semicolon. It is what separates
    # our MTA's stamp from one the sender wrote (ISSUE-249). Blank, the default,
    # selects the topmost header and trusts that "topmost" means "ours" — sound
    # while the MTA stamps, and inverted the moment it stops, since element 0 is
    # then whatever the sender put there and a forged `dmarc=pass` reads as a
    # healthy path.
    #
    # Setting it is the operator's statement that their MTA stamps with this id,
    # so a message carrying no header of ours warns on its own, without
    # `dmarc_canary_warn_on_missing`. That flag stays scoped to what it always
    # meant: our stamp is there but carries no DMARC verdict.
    #
    # Blank changes which header is *selected*, and nothing else — but note that
    # the alignment check ISSUE-249 added runs on whichever header is selected,
    # scoped or not. So a deployment on the default config does gain one new
    # warning class on upgrade: a `dmarc=pass` whose `header.from` is not the
    # `From:` domain the mail routed on. That is a real finding rather than
    # noise, and it is why this is not "blank means nothing changed".
    authserv_id: str = ""
    imap_timeout_seconds: int = 30  # socket timeout for IMAP connections (0/unset → 30)
    # "tls" (implicit) or "starttls"; blank infers from the port, 993 and 465
    # being implicit TLS. Every mode verifies the certificate (`mail.connect`).
    imap_security: str = ""
    smtp_security: str = ""
    # Outbound approval floor: the weakest policy any user may run. One of
    # `off` (no holds), `outside_threads` (as `untrusted`, but a recipient with
    # a live grant on the mail's thread also clears), `untrusted` (hold unless
    # every recipient is explicitly trusted), `all` (hold unless every
    # recipient is one of the user's own addresses). A user may tighten past the floor but never loosen below it,
    # so this is the operator's minimum rather than a default. `untrusted` on a
    # fresh install: the gate exists because prose rules against committing on
    # the principal's behalf lose to context pressure, and an install that ships
    # with it off has no gate at all. See istota.mail.outbound_policy.
    outbound_approval_floor: str = "untrusted"
    # What a user who never chose a policy runs: one of the floor's values, at
    # or above it. Empty means the floor, so an install that never sets this
    # behaves as before. A user may still pick anything at or above the floor.
    outbound_approval_default: str = ""
    # Whether first-contact mail to a user's plus address from a sender with no
    # trust and no thread runs without asking the user, for every user who has
    # not chosen (`user_profiles.answer_unknown_senders`). Changes nothing
    # outbound. See istota.mail.correspondence.
    answer_unknown_senders_default: bool = False
    # An unknown sender is answered only when the mail server proves the
    # address. True also takes a domain with no DMARC policy, when one of its
    # own DKIM signatures passed.
    answer_senders_without_dmarc: bool = False
    # The header the mail server puts its spam verdict in, read on a stranger's
    # first mail. It counts only above the topmost Received line, where a sender
    # cannot write. Blank reads none.
    spam_header: str = "X-Spam-Status"
    # Whether a small model reads a stranger's first mail before a run starts
    # (`mail.stranger_triage`), which one, and a hang bound on the call.
    stranger_classifier: bool = True
    stranger_classifier_model: str = "classifier"
    stranger_classifier_timeout_seconds: float = 20.0
    # The hour, on the account's own clock, its daily list of mail nobody
    # answered is written (`mail.filed_mail`).
    filed_mail_digest_hour: int = 8
    # How long a held draft's one-use review link stays usable, clamped to
    # `DRAFT_LINK_TTL_RANGE`. Its own key: `[secret_links] ttl_seconds` caps
    # at an hour, and a held mail is often answered the next day.
    draft_link_ttl_seconds: int = 86400
    # After a task holds mail in a private Talk room or the private WhatsApp
    # chat, post a notice there with a review link per draft. Off: no notice.
    draft_links: bool = True
    # A reply to a single-draft notice or a parked question is read by a small
    # classifier that sees only that message (`rooms.offers`). Off: notices
    # and links stay, and only exact words answer.
    draft_reply_answers: bool = True
    # A role alias resolved per brain namespace, like `[speech_gate] model`.
    draft_reply_model: str = "classifier"
    # A hang bound on the classifier call, floored at 1 second.
    draft_reply_timeout_seconds: float = 8.0
    # draft_answer_decisions rows; 0 keeps them forever.
    draft_reply_decision_retention_days: int = 30
    # A per-thread outbound grant lapses after this many days with no mail
    # from Istota to that address on that thread; 0 never lapses.
    # See istota.mail.thread_grants.
    thread_grant_idle_days: int = 30

    @property
    def bot_local_part(self) -> str:
        """The local part of ``bot_email``, lowercased; empty unless it is one address."""
        return self.bot_email.rsplit("@", 1)[0].lower() if self.bot_domain else ""

    @property
    def bot_domain(self) -> str:
        """The domain of ``bot_email``, lowercased; empty unless it is one address."""
        if not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+", self.bot_email):
            return ""
        return self.bot_email.rsplit("@", 1)[1].lower()

    @property
    def effective_smtp_user(self) -> str:
        return self.smtp_user or self.imap_user

    @property
    def effective_smtp_password(self) -> str:
        return self.smtp_password or self.imap_password


@dataclass
class BrowserConfig:
    """Browser container configuration.

    ``private_hosts`` is set by the loader from ``[private_hosts]``: the names
    Chrome may reach on a non-public address. The container mounts no config,
    since it runs hostile pages, so `istota-stack` hands it this list alone.
    A change restarts the stack. No entry reaches the container's own loopback.
    """
    enabled: bool = False
    api_url: str = "http://localhost:9223"
    vnc_url: str = ""  # external noVNC URL for user access
    private_hosts: list[str] = field(default_factory=list)


# The parts of Istota that can read the web through the VPN. `istota-stack` has
# its own copy, held to this one by `TestTheVpnReader`.
VPN_PARTS: tuple[str, ...] = ("browser", "web_fetch", "feeds")

#: What reads of the VPN's sites are to do while the host has the VPN
#: suspended: go out from this server's own address, or fail.
VPN_WHEN_DOWN: tuple[str, ...] = ("direct", "block")


@dataclass
class VpnConfig:
    """A WireGuard VPN that web reads leave through (``[vpn]``).

    The parts in ``uses`` read ``hosts`` and their subdomains through it, or
    every site with ``all_sites``. Every other read is direct. The keys are stack
    secrets the daemon never sees, so :meth:`problem` cannot speak for them.
    """
    enabled: bool = False
    # One of `VPN_PROVIDERS`. An unknown name is kept, and is a `problem`.
    provider: str = ""
    # Of `VPN_PARTS`. Empty is none of them.
    uses: list[str] = field(default_factory=lambda: list(VPN_PARTS))
    # Normalised as `net_guard.normal_host` does.
    hosts: list[str] = field(default_factory=list)
    # Every public site, whatever `hosts` says.
    all_sites: bool = False
    # Read directly, with their subdomains. Wins over both settings above.
    direct_hosts: list[str] = field(default_factory=list)
    # One of `VPN_WHEN_DOWN`. Unset is "direct", and an invalid value "block".
    when_down: str = "direct"
    # Where it leaves from. An empty list does not limit, and `relays` wins.
    countries: list[str] = field(default_factory=list)
    cities: list[str] = field(default_factory=list)
    relays: list[str] = field(default_factory=list)
    # Leave only from servers the provider owns, here and in `exits`. Anything
    # written that is not a boolean is on.
    owned_only: bool = False
    # Other places to leave from, by the name `host_exits` gives them: a list of
    # relays, or a table with `country` and `city`, where an empty city is the
    # whole country. An exit with no relay left is kept, and what is read
    # through it fails.
    exits: dict[str, list[str] | dict[str, str]] = field(default_factory=dict)
    # The exit of a host and its subdomains, or `DEFAULT_EXIT`. A host here is
    # read through the VPN whether or not `hosts` has it. A name that is no exit
    # is kept, and the host's reads fail.
    host_exits: dict[str, str] = field(default_factory=dict)
    # The tunnel's own IPv4 interface address, from the provider's config.
    address: str = ""
    # The server as IPv4:port and its public key, for "custom" alone.
    endpoint: str = ""
    public_key: str = ""
    # The exit lists that were written and lost every entry to validation, set
    # by the loader: an empty list would otherwise read as "any country".
    emptied_exits: tuple[str, ...] = ()

    def problem(self) -> str | None:
        """Why an enabled VPN cannot start, or None. None as well while it is off."""
        found = self.problem_and_key()
        return found[1] if found else None

    def problem_and_key(self) -> tuple[str, str] | None:
        """``problem``'s answer after the ``[vpn]`` key it is about."""
        found = self._problem()
        return (found[0], without_wireguard_keys(found[1])) if found else None

    def _problem(self) -> tuple[str, str] | None:
        if not self.enabled:
            return None
        if not self.provider:
            return "provider", f"[vpn] provider is not set (one of: {', '.join(VPN_PROVIDERS)})"
        if self.provider not in VPN_PROVIDERS:
            return "provider", (
                f"[vpn] provider {self.provider!r} is not a known provider "
                f"(one of: {', '.join(VPN_PROVIDERS)})"
            )
        if not self.address:
            return "address", "[vpn] address is not set (the IPv4 address in the provider's WireGuard config)"
        if _ipv4_interface(self.address) is None:
            return "address", (
                f"[vpn] address {self.address!r} is not one IPv4 address, "
                'such as "10.64.0.2/32"'
            )
        if self.owned_only and self.provider != VPN_EXITS_PROVIDER:
            return "owned_only", (
                f"[vpn] owned_only needs provider {VPN_EXITS_PROVIDER}, the only one whose "
                "server list says which servers it owns"
            )
        if self.provider == "custom":
            if not _is_ipv4_endpoint(self.endpoint):
                return "endpoint", (
                    f"[vpn] endpoint {self.endpoint!r} is not an IPv4 address and port, "
                    'such as "192.0.2.10:51820", which provider "custom" needs'
                )
            if not _is_wireguard_key(self.public_key):
                # The value is left out: it may be a private key pasted by mistake.
                return "public_key", (
                    "[vpn] public_key is not a WireGuard public key (32 bytes of base64), "
                    'which provider "custom" needs'
                )
            return None
        if self.emptied_exits:
            return self.emptied_exits[0], f"[vpn] {' and '.join(self.emptied_exits)} has no valid entry"
        if self.provider == "windscribe" and self.countries and not self.relays:
            return "countries", (
                "[vpn] countries cannot be used with windscribe, whose servers are listed "
                "by city; use cities or relays"
            )
        return None

    def sites(self) -> tuple[str, ...]:
        """The sites the VPN is for, as `VpnRoute.hosts` has them. A host with an
        exit of its own is one."""
        through = [ALL_HOSTS] if self.all_sites else list(dict.fromkeys([*self.hosts, *self.host_exits]))
        if not through:
            return ()
        return (*through, *(DIRECT_MARK + host for host in self.direct_hosts))

    def in_use(self) -> bool:
        """Whether any read is meant for the VPN. The host watches it only then.

        A named exit is enough: the browser can be told to read by one."""
        return bool(self.enabled and self.uses and (self.sites() or (self.exits and "browser" in self.uses)))

    def route(self, part: str) -> VpnRoute:
        """What one of `VPN_PARTS` asks per connection. Off, or not in ``uses``,
        is a route with no hosts.

        `problem` plays no part: the listed hosts of a VPN that cannot start
        must fail, not go out directly.
        """
        if part not in VPN_PARTS:
            raise ValueError(f"unknown part {part!r} (one of: {', '.join(VPN_PARTS)})")
        if not self.enabled or part not in self.uses:
            return VpnRoute()
        # Only this provider has the relays, so with another one those reads fail.
        named = self.provider == VPN_EXITS_PROVIDER
        exits: list[tuple[str, tuple[str, ...] | Place]] = []
        for name, written in self.exits.items():
            if not named:
                exits.append((name, ()))
            elif isinstance(written, dict):
                exits.append((name, Place(**written)))
            else:
                exits.append((name, tuple(written)))
        return VpnRoute(
            self.sites(),
            exits=tuple(exits),
            host_exits=tuple((host, name if named else "") for host, name in self.host_exits.items()),
            owned_only=self.owned_only,
        )


@dataclass
class TranscriptionConfig:
    """The speech-to-text model of the install (``[transcription]``)."""
    # A name in `local_models.SPEECH_MODELS`, a file on the Hugging Face Hub, or
    # "" for no transcription. An invalid value is kept, and is a `problem`.
    model: str = next(iter(SPEECH_MODELS))

    def problem(self) -> str | None:
        """Why the setting names no model, or None. None as well while it is off."""
        try:
            parse_speech_model(self.model)
        except ValueError as e:
            return f"[transcription] model: {e}"
        return None


@dataclass
class WordPressConfig:
    """Operator settings for the `wordpress` skill.

    ``private_hosts`` is set by the loader from ``[private_hosts]``: the host
    names a site may resolve to a non-public address (a ddev or wp-env site on
    loopback). Operator-only on purpose: it is exactly what the skill's SSRF
    rule protects, so no user file reaches it.

    ``max_upload_mb`` caps one file a media upload sends, checked against the
    open file's own size before any byte is read.
    """
    private_hosts: list[str] = field(default_factory=list)
    max_upload_mb: int = 25


@dataclass
class MailAccountsConfig:
    """Operator settings for the mail accounts users connect (`[mail_accounts]`).

    Its own table rather than keys under ``[email]``: ``[email]`` is the bot's
    mailbox and is off by default, and user accounts work without it.

    ``enabled`` off keeps the rows but makes every account unreachable.
    ``allow_send`` off makes every account behave as ``read``.
    ``private_hosts`` is set by the loader from ``[private_hosts]``: the names
    a user's account may reach on a private address, where the daemon sends that
    user's mail password. Operator-only for the reason WordPressConfig gives.
    """
    enabled: bool = True
    allow_send: bool = True
    max_per_user: int = 10
    private_hosts: list[str] = field(default_factory=list)


@dataclass
class SharingOcmConfig:
    """Receiving Open Cloud Mesh folder shares (`[sharing.ocm]`).

    Served on ``[site] hostname``, so federated ids are
    ``<user_id>@<site hostname>``. Off by default: the routes it adds are the
    web app's first fully unauthenticated public ones.
    """
    enabled: bool = False
    max_pending_per_user: int = 20
    pending_days: int = 14
    max_discovery_fetches_per_minute: int = 30


@dataclass
class SharingConfig:
    """What users share with Istota through open protocols (`[sharing]`).

    ``private_hosts`` is set by the loader from ``[private_hosts]``: the names
    a feed or a sharing server may reach on a private address, and the only
    hosts plain http may reach. ``ics_poll_interval`` is clamped to at least
    300 seconds. ``events_per_task`` caps the creates, updates and cancels on
    Istota's own calendar in one task attempt; 0 turns those writes off.
    """
    private_hosts: list[str] = field(default_factory=list)
    ics_poll_interval: int = 900
    ics_max_bytes: int = 2 * 1024 * 1024
    ics_max_feeds_per_user: int = 10
    events_per_task: int = 10
    ocm: SharingOcmConfig = field(default_factory=SharingOcmConfig)


#: The floor `[sharing] ics_poll_interval` is clamped to: a provider's secret
#: address is polled no more often than this.
ICS_POLL_INTERVAL_MIN = 300


@dataclass
class RelicsConfig:
    """Self-contained pages Istota makes for a user (`[relics]`, `istota.relics`)."""
    enabled: bool = True
    max_per_user: int = 50


@dataclass
class SecretLinksConfig:
    """Links that let a user enter a secret without a web session (`[secret_links]`).

    ``ttl_seconds`` is how long a link stays usable, clamped to
    ``SECRET_LINK_TTL_RANGE``. ``job_link_ttl_seconds`` is the same for the link
    posted with a scheduled job's declared requests (#1336), clamped to
    ``DRAFT_LINK_TTL_RANGE``: its own key, as `[email] draft_link_ttl_seconds` is,
    because a request is often read hours later and an expired one can only be
    decided signed in.
    """
    ttl_seconds: int = 900
    job_link_ttl_seconds: int = 86400


#: One minute to one hour: long enough to reach a password manager, short
#: enough that a link left in a chat backup is dead.
SECRET_LINK_TTL_RANGE = (60, 3600)

#: `[email] draft_link_ttl_seconds`: five minutes to two days.
DRAFT_LINK_TTL_RANGE = (300, 172800)

#: `[email] draft_reply_timeout_seconds`: below a second no model answers.
DRAFT_REPLY_TIMEOUT_MIN = 1.0


#: `[i18n] languages` when the config names none: common European languages.
#: Every language Babel knows would be some 700 entries in one dropdown.
DEFAULT_I18N_LANGUAGES = ("en", "cs", "de", "es", "fr", "it", "nl", "pl", "pt", "sv", "uk")

#: `[i18n] batch_size`: strings per translator call.
I18N_BATCH_SIZE_RANGE = (1, 50)

#: `[i18n] timeout_seconds`: below this no model answers a batch.
I18N_TIMEOUT_MIN = 5.0


@dataclass
class I18nConfig:
    """The per-user language and the translated string catalog (`[i18n]`).

    ``languages`` are the tags a user may choose in Settings, normalized at load
    by `i18n.languages.normalize`; English is always offered and is the source
    every translation is made from. ``model`` translates the catalog in the
    background and ``check_model`` judges the back-translation of safety
    strings; both are role aliases or model refs. ``max_strings_per_hour`` caps
    translator work (0 stops new translation). Off, everyone reads English.
    """
    enabled: bool = True
    languages: list[str] = field(default_factory=lambda: list(DEFAULT_I18N_LANGUAGES))
    model: str = "general"
    check_model: str = "classifier"
    timeout_seconds: float = 120.0
    batch_size: int = 20
    max_strings_per_hour: int = 500


# What a host in `[private_hosts]` may look like: a host name (with an optional
# trailing dot) or an IP literal. A URL or a port matches nothing. The one other
# form is `net_guard.is_wildcard_host`'s, kept apart because `mail/accounts.py`
# validates a host a user typed with this string. `host/istota-stack`'s
# `browser_private_hosts` carries a copy a test holds equal.
PRIVATE_HOST_PATTERN = (
    r"^([A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*\.?|[0-9A-Fa-f.]*:[0-9A-Fa-f.]*:[0-9A-Fa-f:.]*)$"
)

# Who a `[private_hosts]` grant can name. Each is both the consumer's name in the
# table and the `Config` attribute holding its field. What a grant lets each one
# do differs, which is why the table names them: see the consumer table in
# `docs/reference/configuration/core.md`.
PRIVATE_HOST_CONSUMERS: tuple[str, ...] = (
    "browser", "wordpress", "mail_accounts", "sharing", "servarr", "feeds", "heartbeat",
    "egress", "ntfy", "bookmarks", "developer",
)

# The consumers that take no wildcard. A task writes the host the first two reach,
# so with one it could name any host below it. A `developer` grant opens the host
# to a task's shell.
PRIVATE_HOST_EXACT_CONSUMERS: tuple[str, ...] = ("heartbeat", "egress", "developer")


# The WireGuard providers gluetun has a server list for, at the version
# `docker/docker-compose.vpn.yml` pins, and "custom": one server the operator
# names by address and public key.
VPN_PROVIDERS: tuple[str, ...] = (
    "airvpn", "fastestvpn", "ivpn", "mullvad", "nordvpn", "protonvpn", "surfshark",
    "windscribe", "custom",
)

# The provider whose relays `[vpn] exits` names.
VPN_EXITS_PROVIDER = "mullvad"

# The `[vpn]` lists that pick the exit.
VPN_EXIT_KEYS: tuple[str, ...] = ("countries", "cities", "relays")


# The browser API's service token: the daemon and the skill CLIs that call that
# API send it. Generated by `istota-stack`, into a secrets file of this name.
BROWSER_API_TOKEN_VAR = "ISTOTA_BROWSER_API_TOKEN"

# The arr apps the `servarr` skill knows, in the order every multi-app verb
# visits them, and the add defaults each one takes. Authoritative here so the
# loader can validate `[servarr]` without importing the skill package;
# `skills/servarr/apps.py` builds its API table on these and a test holds the
# two equal.
SERVARR_APPS = ("sonarr", "radarr", "lidarr", "prowlarr")
SERVARR_RESERVED_APPS = ("bazarr",)
SERVARR_DEFAULT_FIELDS: dict[str, tuple[str, ...]] = {
    "sonarr": ("quality_profile", "root_folder", "monitor"),
    # Films are always added monitored, so radarr takes no `monitor` default.
    "radarr": ("quality_profile", "root_folder", "minimum_availability"),
    "lidarr": ("quality_profile", "root_folder", "metadata_profile", "monitor"),
    "prowlarr": (),
}


def servarr_key_variable(app: str) -> str:
    """The variable an arr app's API key arrives in: `ISTOTA_SERVARR_<APP>_API_KEY`.

    Lowercased, it is the stack secrets file `istota-secrets` exports it from
    (`setup_wizard.SECRET_NAMES`). It wins over an inline `api_key`.
    """
    return f"ISTOTA_SERVARR_{app.upper()}_API_KEY"


#: Set by the daemon on a skill CLI's environment: the arr apps whose key the
#: daemon's environment holds, comma-separated. Names only, never a key. The
#: keys reach the servarr CLI alone, so any other skill CLI would otherwise
#: judge every app keyless (#771, #772).
SERVARR_DAEMON_KEYED_VAR = "ISTOTA_SERVARR_DAEMON_KEYED"


def servarr_daemon_keyed_env(environ: Mapping[str, str]) -> dict[str, str]:
    """``{SERVARR_DAEMON_KEYED_VAR: "radarr,sonarr"}`` for the apps whose key
    ``environ`` holds, or ``{}`` when it holds none."""
    keyed = [app for app in SERVARR_APPS if environ.get(servarr_key_variable(app), "").strip()]
    return {SERVARR_DAEMON_KEYED_VAR: ",".join(keyed)} if keyed else {}


@dataclass
class ServarrApp:
    """One arr app of the install-wide connection: where it is and its key.

    The key is full admin on the app, so it is kept out of ``repr``; it is read
    only by the skill CLI, host-side, into one request header.
    """
    url: str
    api_key: str = field(repr=False)


@dataclass
class ServarrConfig:
    """Operator settings for the `servarr` skill.

    ``apps``: the install-wide connection, keyed by app name, each with
    ``url`` and ``api_key`` (secret). An app with no entry is not configured.

    ``requesters``: user ids, besides admins, who get the requester tier.
    Admins never need listing. Empty means only admins can use the skill.

    ``private_hosts``: set by the loader from ``[private_hosts]``. The host
    names or IP literals an app may resolve to a non-public address.
    Operator-only, same reasoning as WordPressConfig. Plain HTTP is allowed only
    to a host in this list.

    ``defaults``: per-app add defaults, keyed by app name, each a table with any
    of quality_profile, root_folder, metadata_profile (lidarr only),
    minimum_availability (radarr only), monitor.

    ``incomplete_apps``: set by the loader, never from the file. The names of
    ``[servarr.apps.<app>]`` tables the loader dropped for a missing ``url`` or
    API key (from ``servarr_key_variable(app)`` or an inline ``api_key``), so
    doctor and the admin card can say so; the skill never reads it.

    ``keyless_apps``: set by the loader, never from the file. Those of
    ``incomplete_apps`` that had a URL and lacked only the key, which lives in
    the daemon's environment; doctor reads absence there as a verdict only
    where the environment could have held it.

    ``daemon_keyed_apps``: set by the loader, never from the file. Those of
    ``keyless_apps`` whose key the daemon says it holds
    (``SERVARR_DAEMON_KEYED_VAR``): configured, with the key out of sight of
    this process only.
    """
    apps: dict[str, ServarrApp] = field(default_factory=dict)
    requesters: list[str] = field(default_factory=list)
    private_hosts: list[str] = field(default_factory=list)
    defaults: dict[str, dict[str, str]] = field(default_factory=dict)
    lookup_timeout_seconds: int = 30
    release_search_timeout_seconds: int = 120
    incomplete_apps: list[str] = field(default_factory=list)
    keyless_apps: list[str] = field(default_factory=list)
    daemon_keyed_apps: list[str] = field(default_factory=list)


@dataclass
class DevboxConfig:
    """Per-user devbox container — persistent Linux workbench.

    The ``istota-skill devbox`` CLI speaks the **exec transport** to a server
    running inside ``devbox-<user_id>``, over the per-user socket at
    ``{exec_socket_dir}/{user_id}/exec.sock``. In the stack, the containers
    themselves come from ``istota devbox compose-file``, which renders one
    service per entry in ``users`` (``devbox/compose_file.py``).

    **Nothing here reaches the Docker API, from a sandbox or from the daemon.**
    ``reset`` used to be the one verb spoken in Docker; it is a ``restart``
    request on the exec transport now, and the container's restart policy
    brings the box back. The credential proxy used to inspect containers to
    authenticate a peer; it is identified by which per-user socket a client
    reached instead (``devbox/proxy.py``).

    **``enabled`` is one switch doing two jobs, on purpose.** It offers the
    devbox skill *and* it is what :func:`devbox_container_backend` derives the
    developer skill's execution target from, both for the users in ``users``
    alone (:func:`user_has_devbox`). They used to be separate, and the
    separation only ever produced states nobody wanted: ``enabled = true`` with
    ``[developer.container] backend = "none"`` gave the model a devbox skill
    whose every verb but ``reset`` refused, and the reverse asked the developer
    skill to reach a container the role had not built. A deployment that runs a
    devbox and does not develop in it is not a shape worth a config key.
    """
    enabled: bool = False
    container_prefix: str = "devbox-"           # container name = f"{prefix}{user_id}"
    max_output_bytes: int = 102_400             # stdout/stderr cap per stream in the JSON envelope
    # The users who get a devbox: one compose service each, and one
    # credential-proxy listener each in the daemon. Empty means nobody.
    users: list[str] = field(default_factory=list)
    # The users whose devbox may fetch the tokens of their own Git accounts over
    # the credential socket. Code in such a box can read and export them.
    forge_users: list[str] = field(default_factory=list)
    # Per-container limits and logging, rendered into each service.
    mem_limit: str = "4g"
    cpus: float = 2.0
    pids_limit: int = 512
    # Kept by the exec server, which stops a command that passes one: Docker has
    # no disk limit on ext4. A percentage of the machine's disk, or a size such
    # as "20g"; "0" is off. `disk_limit` is one box's home and repositories,
    # `disk_min_free` what the disk itself keeps free of every box's commands.
    disk_limit: str = DEFAULT_DISK_LIMIT
    disk_min_free: str = DEFAULT_DISK_MIN_FREE
    log_max_size: str = "10m"
    log_max_file: int = 3
    # The devbox network's fixed subnet. The VM's egress unit
    # (host/istota-devbox-egress.sh) drops metadata, link-local, RFC 1918 and
    # CGNAT destinations from this source range, so the two must agree.
    network_subnet: str = "172.30.0.0/24"
    #
    # **There is deliberately no `exec_socket_dir` here.** The skill CLI reads
    # `[developer.container] exec_socket_dir` through `config.exec_socket_path`,
    # the same helper the executor's bwrap bind and the `doctor` transport check
    # use, so there is one spelling of `/run/istota-exec` in the tree. A mirror
    # of it in this block could only ever be dead — `ContainerConfig` carries a
    # non-empty default, so its value always wins — or a second knob for a value
    # the design says must have one.


@dataclass
class ConversationConfig:
    enabled: bool = True
    lookback_count: int = 25
    selection_model: str = "classifier"  # role alias: `fast` unless `[models.aliases] classifier` binds it
    selection_timeout: float = 30.0
    skip_selection_threshold: int = 3  # Include all messages if history ≤ this
    use_selection: bool = True  # If False, include all messages without LLM selection
    always_include_recent: int = 5  # Always include this many recent messages without selection
    context_truncation: int = 0  # Max chars per bot response in context (0 to disable)
    context_recency_hours: float = 0  # Include older messages only if within this window (0 to disable)
    context_min_messages: int = 10  # Always include at least this many recent messages regardless of age
    previous_tasks_count: int = 3  # Number of recent unfiltered tasks to inject into context
    talk_context_limit: int = 100  # Messages to fetch from Talk API for context (max 200)


#: The shipped `[speech_gate.ack_reactions]`. No ``default`` entry, so
#: ``ack_reaction`` still answers an ack of no named kind. Ansible's
#: ``istota_speech_gate_ack_reactions`` restates it; a test holds the two
#: equal.
DEFAULT_ACK_REACTIONS: dict[str, tuple[str, ...]] = {
    "thanks": ("👍", "🐙"),
    "agreement": ("👌",),
    "funny": ("😄", "🐙"),
    "celebration": ("🎉",),
}


@dataclass
class SpeechGateConfig:
    """Whether the bot replies to an unaddressed turn in a multi-human room.

    Read by ``speech_gate``. ``mode`` is ``"mention"`` (reply only when
    addressed, which is Talk's rule), ``"classifier"`` (a cheap model decides)
    or ``"off"`` (always reply). An unrecognised mode fails closed at the gate.
    ``disposition`` widens the classifier's speak cases: ``"reserved"`` or
    ``"friendly"`` (also answers thanks and reactions to the bot's last
    answer, in one short line). An unrecognised value reads as ``reserved``.
    ``ack_reaction`` is the emoji a friendly room's ``ack`` is answered with
    on Talk and in WhatsApp groups, instead of a reply; empty turns that off.
    ``ack_reactions`` (``[speech_gate.ack_reactions]``) maps an ack's type to
    a list of emoji, ``default`` included; it wins over ``ack_reaction``,
    which only fills ``default`` when the table has none. A table in the
    config file replaces `DEFAULT_ACK_REACTIONS` whole, and an empty one
    leaves ``ack_reaction`` alone. Read by ``rooms.ack_reaction``.
    """

    mode: str = "classifier"
    disposition: str = "friendly"
    ack_reaction: str = "👍"
    ack_reactions: dict[str, list[str]] = field(
        default_factory=lambda: {k: list(v) for k, v in DEFAULT_ACK_REACTIONS.items()}
    )
    model: str = "classifier"  # role alias, resolved per brain namespace; not a pin
    window_messages: int = 8  # transcript turns the classifier sees
    max_message_chars: int = 400  # per-turn cap on the window's older turns
    # Cap on the newest turn, the one before it and the bot's last message.
    recent_message_chars: int = 8000
    # Covers a `claude` CLI cold start on a busy host: 4.4 to 7.6 s measured,
    # and a timeout fails closed (ISSUE-667). It is also a hang bound: a Talk
    # poll batch waits up to this times ceil(turns / 4) plus 5 s on its pass.
    timeout_seconds: float = 20.0
    decision_retention_days: int = 30  # speech_gate_decisions rows; 0 keeps them forever


@dataclass
class SchedulerConfig:
    # 5, not 2, because 5 is what every deployment actually runs: the Ansible
    # template, the Docker render, `config.example.toml` and `istota setup` all
    # write it. The dataclass said 2 and the loader's own `.get()` said 5, and
    # nothing reconciled them -- so the value depended on whether a `[scheduler]`
    # header happened to be present, and the local install (whose wizard writes
    # that header with one unrelated key under it) got 5. Resolving to 2 would
    # have quietly put every laptop install on 2.5x the database polling.
    poll_interval: int = 5  # seconds between task queue checks
    dispatch_interval: float = 0.5  # seconds between pending-task dispatch scans within a poll tick (0 or >= poll_interval = legacy single dispatch per tick)
    email_poll_interval: int = 60  # seconds between email polls
    email_poll_batch_size: int = 50  # messages one poll tick will walk. A batch boundary, not a window: the remainder is left for the next tick and drains, rather than falling off the end (ISSUE-250)
    # The inbound email volume budget (ISSUE-250). `bot+{user_id}@domain` is
    # public by construction — it is the From: on every mail the bot sends on a
    # user's behalf — so any past correspondent can turn one SMTP transaction
    # into a paid model invocation on someone else's account. These bound how
    # much of that a user's account will pay for. Over-budget mail is *filed*
    # (`routing_method="throttled"`, left in the mailbox, reachable with
    # `email from-senders`), never dropped. 0 on either count disables it.
    email_rate_limit_messages: int = 60  # email-origin tasks per user per window
    email_sender_rate_limit_messages: int = 20  # …and per (user, sender), so one loud correspondent throttles alone
    email_rate_limit_window_seconds: int = 3600  # the sliding window both counts run over
    # The limits of an account that answers strangers (#1643,
    # `mail/stranger_limits.py`). Counted in the database, so a restart grants
    # nothing. Mail over the first two or the sender's is filed; over the rest it
    # is left for a person. 0 disables one.
    email_stranger_hourly_limit: int = 10  # strangers' first mails answered per account per hour, all strangers together
    email_stranger_daily_limit: int = 30  # …and per day
    email_stranger_thread_daily_limit: int = 60  # runs per day for later mail on the threads strangers opened
    email_stranger_sender_daily_limit: int = 10  # runs per day for one stranger's address
    email_trusted_sender_daily_limit: int = 60  # …and for a trusted address whose mail passes the sender check
    email_stranger_thread_answers: int = 6  # answers on a stranger's thread before a person has to step in
    email_trusted_thread_answers: int = 20  # …and on a thread a trusted sender writes on
    email_stranger_classifier_daily_limit: int = 200  # first mails the classifier reads per account per day; past it they are left for a person
    email_passed_on_hourly_limit: int = 10  # notes per hour about mail that an account nobody reads left for a person; past it one says that more wait
    email_sender_flag_hold_threshold: int = 3  # counted injection flags that hold an address's mail; 0 or less turns holding off, flags are still recorded
    email_sender_flag_window_days: int = 90  # age past which a flag stops counting and is pruned; 0 or less means flags never age
    # Which queue inbound mail lands on. Background by default: email is the one
    # surface an unauthenticated stranger can create work on, and the one whose
    # latency expectation is loosest (the poll interval alone is 60s), so it
    # should not compete with a live Talk or web-chat turn for the interactive
    # worker slots. "foreground" restores the pre-ISSUE-250 behaviour.
    email_task_queue: str = "background"
    email_confirmation_prompts_per_window: int = 3  # untrusted-sender prompts per (user, sender) per window before they collapse into one notice; 0 = never collapse
    email_max_body_chars: int = 32000  # the body is interpolated whole into the prompt, so one large message is its own amplification; truncated with a marker past this
    email_max_attachment_bytes: int = 26214400  # 25 MiB downloaded+uploaded per message
    email_max_attachment_bytes_per_poll: int = 104857600  # 100 MiB per poll tick, across every message in the batch
    email_max_attachments: int = 20  # attachments saved per message; the byte caps cost an empty part nothing (ISSUE-1069). 0 = unlimited
    briefing_check_interval: int = 60  # seconds between briefing checks
    tasks_file_poll_interval: int = 30  # seconds between TASKS.md file polls (and briefing trigger files); 0 = off
    shared_file_check_interval: int = 120  # seconds between shared file organization checks; 0 = off
    tree_watch_interval: int = 30  # seconds between ETag checks of the bot's Nextcloud root (full Nextcloud integration only); 0 = off: the pollers read on their own intervals, and the VM's mount shows a Nextcloud edit only after its 10-minute cache
    recent_files_interval: int = 60  # seconds between updates of the Files page's Recent list (workspace/recent.py); 0 = off
    heartbeat_check_interval: int = 60  # seconds between heartbeat checks; 0 = off
    db_health_check_interval: int = 86400  # seconds between SQLite quick_check sweeps over per-user DBs
    # Seconds between `istota doctor` sweeps. Matters more than the boot run:
    # the drift we actually see happens *after* boot — the auto-update cron
    # pulls code and restarts services every two minutes without running
    # Ansible, so what is installed changes under a config the daemon already
    # loaded. A boot-only check is blind to exactly that. 0 disables the sweep.
    doctor_check_interval: int = 3600
    # Seconds between developer-worktree reaping sweeps (ISSUE-288, 0 = off).
    # A periodic job rather than a task setup hook, deliberately: setup_env
    # hooks are dispatched for every skill in the index regardless of what the
    # task selected, so a sweep there ran before every Talk reply and every
    # heartbeat tick. A delete path belongs on a stated cadence. Six hours is
    # well under the default 24-hour retention window, so nothing waits long
    # after becoming eligible, and well over the cost of a sweep.
    worktree_reap_interval: int = 21600
    # Seconds between package-cache sweeps (ISSUE-317, 0 = off). Inert when
    # there is no cache root: neither a developer `repos_dir` nor
    # `security.sandbox_cache_dir`. Six hours, matching the worktree reap beside
    # it: the two answer the same disk, and a cache that went over its ceiling
    # is not urgent — it is over budget, not broken.
    sandbox_cache_sweep_interval: int = 21600
    # Seconds between encrypted credential backups (0 = off).
    credential_backup_interval: int = 86400
    # Seconds between Nextcloud profile-picture import ticks (0 = off). Six
    # hours, and the number is a compromise the spec names rather than a round
    # figure: the import runs on a cadence rather than at login (a 10-second
    # Nextcloud timeout in front of authentication) or on render (the live proxy
    # the Nextcloud decoupling is unwinding), so the cost is that a user who has
    # just signed in for the first time sees the initial chip until the next
    # tick. Daily would make that a whole day.
    avatar_import_interval: int = 21600
    # Seconds between per-skill overlay memory-search reindex passes (ISSUE-343,
    # 0 = off). An overlay is a file the *user* writes, so there is no write path
    # to index from — the memory CLI's per-write reindex went with the overlay
    # write verbs, and it never covered a text-editor edit over Nextcloud
    # anyway, which is the authoring mode the file is for. A full directory pass
    # is the only seam that covers every route. Here rather than in the sleep
    # cycle, which is where it first went: `check_sleep_cycles` returns early
    # when `sleep_cycle.enabled` is false and again when the primary brain's
    # breaker is open, and a reindex that makes no brain call has no business
    # behind either gate. Six hours, matching the two sweeps above.
    skill_overlay_reindex_interval: int = 21600
    db_backup_enabled: bool = True  # checkpoint + snapshot local DBs (framework + per-user modules) to the mount so they stay off-host durable now that they've left Nextcloud-synced workspaces
    db_backup_interval: int = 86400  # seconds between DB backup snapshots (default daily)
    db_backup_dir: str = ""  # snapshot destination; empty = {nextcloud_mount}/Backups/db/snapshots. Backup requires a resolvable destination on durable (off-host) storage
    db_backup_retention: int = 7  # number of newest dated snapshot dirs to keep (0 = keep all). Older dirs are pruned, but any dir holding the newest good copy of a DB is protected from pruning
    scheduler_stats_interval: int = 60  # seconds between scheduler_stats health-line emits (0 = disabled)
    loop_stall_alert_seconds: int = 180  # alert if the main dispatch loop hasn't ticked in this long (0 = disabled)
    # Host memory-pressure instrumentation (host_pressure.py). The breadcrumb is
    # a fixed-cadence one-line record of MemAvailable / Shmem / SwapFree / PSI /
    # per-tmpfs usage, written whether or not anything is wrong. The 2026-08-20
    # outage accumulated ~35 MB/hour of unreclaimable shmem for five days and
    # never crossed a threshold until the day it became fatal, so a
    # threshold-gated record could not have seen it — hence unconditional, and
    # hence not gated on a delta either (the flat stretches are what bound when
    # an accumulation started). 288 lines a day at the default interval.
    host_pressure_enabled: bool = True  # master switch for host-pressure sampling
    host_pressure_breadcrumb_interval_seconds: int = 300  # cadence of the breadcrumb line (0 = disabled)
    # Sampling for the admission gate and the threshold snapshot. Separate from
    # the breadcrumb: the breadcrumb is a series and wants a slow, regular
    # cadence, while the gate wants a reading recent enough to act on.
    host_pressure_sample_interval_seconds: int = 30  # cadence of the gate/snapshot sample (0 = disabled)
    host_pressure_psi_threshold: float = 40.0  # `memory some avg10` above this counts as pressure
    host_pressure_alert_cooldown_seconds: int = 900  # min gap between snapshots + admin notifications
    # Third snapshot trigger, from the production series rather than from
    # theory. On 2026-08-21 the host took 1.52 GB of shmem in under five
    # minutes with `memory some avg10` peaking at 0.07 and MemAvailable never
    # below 2.9 GB — zram absorbed it exactly as intended, and both of the
    # triggers above were right not to fire. But that burst is the one event in
    # 24 hours whose attribution anyone would want, and without this key the
    # snapshot could never fire on it. Deliberately not wired into the
    # admission gate: a residue is a reason to collect evidence, not a reason
    # to refuse work. 0 disables. Baseline residue on that host is ~80 MB.
    host_pressure_shmem_unaccounted_alert_mb: int = 1024
    # Read-only GET handle, used only to ask Docker which pid a container has
    # so its tmpfs can be read through /proc/<pid>/root. Named here rather than
    # borrowed from [devbox] because the browser container matters to this
    # module whether or not devbox is enabled. Empty disables container lookup.
    host_pressure_docker_socket: str = "/var/run/docker.sock"
    # Admission gate (C2). Below this, dispatch spawns no new worker and pending
    # tasks stay pending until the next tick. A floor, not a predictor: it makes
    # no estimate of what the new task would need. Running tasks are never
    # touched — the gate is on admission only, never on eviction.
    min_available_memory_mb: int = 768
    # Per-task containment (A6). The gate above refuses *new* work when the
    # host is already squeezed; this bounds what a task that did start can do,
    # which is the half that would have prevented the incident — its trigger was
    # one task's test suite, admitted onto a host with room for it.
    #
    # Inert wherever `Delegate=` has not been applied: `task_cgroup.create`
    # returns None, logs the reason once, and the task spawns exactly as it did
    # before. That is the deployment shape for anything not running the Ansible
    # unit files, so "on by default" here does not mean "enforced by default".
    task_cgroup_enabled: bool = True
    # `memory.max` for a task cgroup. A tree past this is OOM-killed inside its
    # own cgroup: one failed task rather than a global OOM that picks an
    # unrelated victim. 0 leaves memory unbounded (writes `max`), which keeps
    # the cgroup and its other limits.
    task_memory_max_mb: int = 2048
    # `memory.swap.max`, on top of the limit above, which does not count swap.
    # 0 leaves swap unbounded.
    task_swap_max_mb: int = 512
    # The size of a sandbox's own /tmp, which is a tmpfs and so memory. Applied
    # by bwrap, so it holds without a cgroup too. 0 sets no cap.
    task_tmp_max_mb: int = 512
    task_pids_max: int = 512  # `pids.max` — bounds a fork storm
    # `cpu.max` as a percentage of one core (200 = two cores). 0 leaves CPU
    # unbounded and writes no file at all. CPU was never the binding constraint
    # on 2026-08-20 (`cpu full avg10=0`), so this is the original reading of
    # ISSUE-257 rather than a fix for the observed failure.
    task_cpu_max_percent: int = 200
    talk_poll_interval: int = 10  # seconds between Talk polls
    talk_poll_timeout: int = 30  # long-poll timeout for Talk API
    talk_poll_wait: float = 2.0  # max seconds to wait for all rooms before processing available results
    # How often every Talk room is polled regardless of the `lastMessage` gate.
    # Between sweeps only a room the room list says has something new is
    # long-polled. `0` makes every cycle a full sweep, i.e. no gate at all.
    talk_poll_full_sweep_interval: int = 300
    # Progress / event streaming. The event log (task_events table) is the
    # shared bus for all output surfaces; progress_show_* gate whether the
    # executor adapter emits tool_* / progress_text events at all.
    progress_updates: bool = True          # master toggle for Talk progress
    progress_show_tool_use: bool = True    # emit tool_start / tool_end events
    progress_show_text: bool = False       # emit progress_text events (noisy)
    event_log_enabled: bool = True         # write events to task_events table (kill-switch)
    # Narration gate for streamed answer text (stream surfaces — web/repl). A
    # text run emits no text_delta until it crosses this many chars without an
    # intervening tool call; lead-in narration ("Let me check…") stays under it
    # and is discarded at the tool boundary. Higher = fewer narration leaks but
    # short answers token-stream less (they still arrive whole via `result`);
    # lower = more answers animate but longer narration can leak. Watch the
    # `stream_gate:` logs to tune. 0 disables the gate (legacy: deltas stream
    # immediately, narration can leak).
    stream_text_gate_chars: int = 280
    push_notification_threshold_seconds: int = 30  # min task duration before push fires
    push_notification_sources: list[str] = field(default_factory=list)  # source_types that trigger a push; empty = ntfy opt-in only (never a default surface)
    task_timeout_minutes: int = 30  # kill task execution after this
    # Robustness settings
    confirmation_timeout_minutes: int = 120  # auto-cancel pending_confirmation after this
    # A model reads an answer the confirmation rule leaves undecided when it
    # closes on a question naming an action (#1317). Off, or failed, the
    # answer is delivered as it would be with no model.
    confirmation_classifier: bool = True
    confirmation_model: str = "classifier"
    confirmation_timeout_seconds: float = 20.0
    stale_pending_warn_minutes: int = 30  # log warning for tasks pending longer than this
    stale_pending_fail_hours: int = 2  # auto-fail tasks pending longer than this
    max_retry_age_minutes: int = 60  # don't retry stuck tasks asked for (or confirmed) longer ago than this
    worker_heartbeat_seconds: int = 60  # running worker pings liveness this often (0 disables)
    worker_stuck_minutes: int = 10  # reclaim a heartbeating worker's task after this much heartbeat silence (higher = fewer false-dead reclaims of a slow-but-alive worker, slower genuine-crash recovery)
    task_retention_days: int = 7  # delete completed/failed/cancelled tasks older than this
    usage_retention_days: int = 180  # prune token/cost rows after N days, 0 to disable. Deliberately far above task_retention_days — the whole point of a separate table is that spend outlives the task. 180 rather than a year because db_backup snapshots the framework DB into dated dirs and keeps several, so every row is duplicated on the backup target
    traffic_retention_days: int = 90  # prune the record of where tasks send after N days, 0 to disable. An open finding is never pruned
    email_retention_days: int = 7  # delete emails older than N days from IMAP, 0 to disable
    processed_email_retention_days: int = 90  # prune the processed_emails dedup ledger after N days, 0 to disable. Never applied below email_retention_days — a row is what stops a message still in the mailbox from being re-ingested
    temp_file_retention_days: int = 7  # delete temp files older than N days, 0 to disable
    worker_idle_timeout: int = 10    # cumulative-idle seconds a worker lingers (re-checking) before exiting
    worker_idle_poll_interval: float = 0.5  # idle re-check cadence (0 or >= worker_idle_timeout = legacy single coarse wait + recheck)
    main_loop_read_timeout_ms: int = 2000  # busy_timeout for the dispatch scan's read-only queries; a lock past this skips the tick instead of blocking the loop 30s (0 = keep the 30s default)
    max_foreground_workers: int = 5  # instance-level foreground (interactive) worker cap
    max_background_workers: int = 3  # instance-level background (scheduled/briefing) worker cap
    max_module_workers: int = 3  # instance-level cap on module jobs (feeds poll, Garmin sync, ...); always one per user
    user_max_foreground_workers: int = 2  # global per-user fg worker default
    user_max_background_workers: int = 1  # global per-user bg worker default
    # Elapsed-time slot reclassification (C1). A *running* foreground task older
    # than the threshold stops counting against the user's interactive cap and
    # counts against a separate long allowance instead; the task itself is not
    # touched. Reactive rather than predictive on purpose — nothing observable
    # at enqueue time separates "flex the developer skill on a worktree" from
    # "what time is my meeting", and the task that caused the 2026-08-20
    # head-of-line block arrived as an ordinary chat message. No completed
    # foreground task crossed ten minutes in the seven days to 2026-08-20, so
    # the default cannot misfire on an ordinary turn. 0 disables.
    long_task_threshold_minutes: int = 10
    # Per-user cap on *discounted* long tasks. Additive: the per-user foreground
    # thread ceiling becomes user_max_foreground_workers + this. It bounds
    # discounts, not long tasks — a task becomes long while already running, so
    # the cap cannot refuse it retroactively, and long tasks beyond it keep
    # counting as interactive occupancy. 0 disables.
    user_max_long_workers: int = 1
    # Instance-wide budget of discounts, partitioned *inside*
    # max_foreground_workers rather than added to it: total foreground threads
    # stay capped exactly as before, with at most this many of them discounted.
    # The box's worst-case memory exposure is the subject of this whole feature
    # and must not grow to buy per-user fairness. 0 disables, and like the two
    # above it skips dispatch's per-tick query rather than discarding its result.
    max_long_workers: int = 2
    scheduled_job_max_consecutive_failures: int = 5  # auto-disable after N failures (0 = never)
    # Insertion-time staleness gate for cron-driven tasks. When the daemon
    # comes back from a long outage, jobs and briefings whose computed
    # next_run is older than this threshold are skipped (last_run_at bumped
    # to now so the schedule resumes cleanly) instead of all firing on the
    # first tick. 0 = unlimited (legacy unconditional catch-up).
    cron_max_staleness_minutes: int = 60
    max_subtasks_per_task: int = 10  # cap deferred subtask creations per task (prompt-injection blast radius)
    max_subtask_depth: int = 3  # reject deferred subtask creation when parent chain is this deep (0 = no subtasks)
    max_subtask_prompt_chars: int = 8000  # skip deferred subtasks whose prompt exceeds this (0 = unlimited)
    talk_cache_max_per_conversation: int = 200  # max cached talk messages per conversation
    location_ping_retention_days: int = 365  # delete location pings and looked-up addresses older than this (0 = unlimited)
    log_channel_show_skills: bool = True  # include selected skills in log channel messages


@dataclass
class TrafficConfig:
    """The findings about where tasks send something (`[traffic]`, `istota.outbound`).
    How long they are kept is `[scheduler] traffic_retention_days`."""
    notify: bool = True  # tell the admins of a new finding, and of a problem that happened again
    review: bool = False  # a model call every few days for patterns the rules miss (`outbound/review.py`)
    review_every_days: int = 7
    review_model: str = "general"


@dataclass
class SleepCycleConfig:
    """Sleep cycle (nightly memory extraction) configuration."""
    enabled: bool = True
    cron: str = "0 2 * * *"  # 2am in user's timezone
    memory_retention_days: int = 0  # 0 = unlimited retention
    lookback_hours: int = 24
    auto_load_dated_days: int = 3  # auto-load N days of dated memories into prompts (0 = disabled)
    curate_user_memory: bool = False  # nightly USER.md curation from dated memories and changed facts
    curation_log_summary: bool = True  # post one-line summary to user's log_channel after applied ops
    review_facts: bool = False  # weekly review of facts nobody has confirmed lately; may end them
    extraction_model: str = "general"  # role alias — resolves to SONNET by default; operator-overridable
    curation_model: str = "general"  # role alias — resolves to SONNET by default; operator-overridable
    # Independent of memory_retention_days so default deployments still
    # prune the audit table — KG audit rows are tiny but accumulate
    # several per night per user. 0 = unlimited.
    knowledge_graph_audit_retention_days: int = 365


@dataclass
class ChannelSleepCycleConfig:
    """Channel-level sleep cycle (memory extraction from shared conversations)."""
    enabled: bool = True
    cron: str = "0 3 * * *"  # UTC (after user sleep cycles)
    lookback_hours: int = 24
    memory_retention_days: int = 0  # 0 = unlimited retention
    extraction_model: str = "general"  # role alias — resolves to SONNET by default; operator-overridable


@dataclass
class BriefingConfig:
    """Briefing configuration."""
    name: str
    cron: str  # cron expression, evaluated in user's timezone
    # Display title for the rendered briefing (email subject, archive entry,
    # ntfy title). Blank = derive from ``name`` (``morning`` → "Morning
    # Briefing"). The run date is appended by the renderer, so this is the
    # stable part only. See ``briefings.generate.resolve_briefing_title``.
    title: str = ""
    conversation_token: str = ""  # Talk room to post to
    output: str = "talk"  # delivery surface(s): talk / email / ntfy or a comma list
    components: dict = field(default_factory=dict)
    # Config-authored rich block/source shape (``[[users.X.briefings.blocks]]``).
    # In-memory only — never persisted to ``briefing_configs``; consumed once by
    # the module-DB seeder (``briefings/_migrate``) as an editable baseline.
    # ``compare=False`` keeps it out of ``ensure_briefing`` no-op equality (block
    # edits must not perturb the framework row); ``repr=False`` keeps it terse.
    blocks: list[dict] = field(default_factory=list, repr=False, compare=False)
    # Set on every entry ``_apply_user_briefings`` builds. Kept as a field
    # because migration journal records store ``asdict(BriefingConfig)`` and
    # are read back with ``BriefingConfig(**record)``.
    from_db: bool = field(default=False, repr=False, compare=False)


@dataclass
class BriefingSharedBlock:
    """A module-owned shared briefing block (shared-kv-curated-content spec).

    A one-block briefing generated *once globally* (no user) under the reserved
    ``__system__`` identity, whose rendered content is written into ``shared_kv``
    at namespace ``briefing_shared_blocks`` / key ``name``. Per-user briefings
    reference it via a ``shared_block`` (or ``kv``) source, collapsing N-way
    duplicate fetch + synthesis to one generation total.

    ``sources`` is a list of ``{"kind": ..., "config": {...}}`` dicts. Only
    user-agnostic kinds (``browse``/``markets``/``email``) are usable; others
    (notably ``rss``, which needs a real feeds user, and the personal built-ins)
    are dropped at generation time. In-memory config only (like
    ``default_briefings``); never persisted to a per-user table — shared blocks
    are global.
    """
    name: str
    # Cron evaluated in the configured shared-block timezone
    # (``[briefings] shared_block_timezone``, default UTC) — global, no
    # per-user timezone.
    cron: str
    title: str = ""
    directive: str | None = None
    render_mode: str = "synthesis"
    enabled: bool = True
    # Whether the generated content renders un-wrapped in a consuming briefing.
    # Set by the admin/writer, honored from the stored shared_kv value — never by
    # a consuming user. Default False → content is untrusted-wrapped, protecting
    # every reader from an injection riding in via one admin's web-derived block.
    trusted: bool = False
    sources: list[dict] = field(default_factory=list)


# Batteries-included canonical shared blocks. Seeded when config declares no
# ``[[briefings.shared_blocks]]`` (parity with how ``[[default_briefings]]`` is
# operator/Ansible-provided). ``world-headlines`` needs the headless browser
# (soft-degrades to an omitted section when it's off); ``markets-summary`` needs
# only yfinance. Both regenerate twice daily in the configured shared-block
# timezone (default UTC), ~15 min before the default 06:00 / 18:00 briefing
# windows, so morning and evening briefings each read a fresh copy; a consuming
# briefing reads them via a ``shared_block`` source with a freshness window,
# so a stale/not-yet-generated block degrades to an omitted section
# (harmless).
DEFAULT_SHARED_BLOCKS: list[dict] = [
    {
        "name": "world-headlines",
        "cron": "45 5,17 * * *",
        "title": "🌍 Headlines",
        "directive": (
            "Synthesize the frontpages into ~8 top world stories, lead with "
            "what's new. Neutral wire-service tone."
        ),
        "render_mode": "synthesis",
        "enabled": True,
        "sources": [
            {"kind": "browse", "config": {"preset": "ap"}},
            {"kind": "browse", "config": {"preset": "reuters"}},
        ],
    },
    {
        "name": "markets-summary",
        # In the default UTC zone: 05:50 is before the US open and 21:50 is
        # after the close in both EST and EDT, so each run carries a finished
        # session. The source labels what it fetched by the NYSE clock.
        "cron": "50 5,21 * * *",
        "title": "📈 Markets",
        # Structured/verbatim: the markets source already emits a formatted
        # emoji quote table; store it as-is with zero LLM passes (no directive).
        # Trusted — pure numbers, no free-text injection surface — so it renders
        # un-wrapped. Every other default/seeded block stays untrusted.
        "directive": "",
        "render_mode": "structured",
        "enabled": True,
        "trusted": True,
        "sources": [
            {"kind": "markets", "config": {}},
        ],
    },
]


@dataclass
class ResourceConfig:
    """User resource configuration (per-user TOML ``[[resources]]`` blocks).

    After the Resources sunset only ``folder`` (an out-of-workspace sandbox
    mount) and ``shared_file`` (internal organizer state) are live types.
    Obsolete credential types (karakeep, monarch, overland, ...) survive only
    in the load-time migration window (``_allow_obsolete=True``) so their
    credentials can be absorbed into the secrets table; calendar /
    email_folder / notes_folder rows are inert and auto-cleaned. todo_file /
    reminders_file are inert too but are *not* auto-cleaned: the fetcher that
    read reminders_file was deleted once the briefings module took over
    reminder selection, and nothing ever read todo_file. They are parsed and
    stored so an existing row survives a config load untouched, and removing
    them is a data migration rather than dead-code cleanup. Service
    credentials live in ``extra`` (read by ``secrets_store``) or the encrypted
    secrets table, not flat fields.
    """
    type: str
    path: str = ""
    name: str = ""
    permissions: str = "read"
    # Arbitrary extra fields (unrecognized TOML keys, incl. base_url/api_key
    # for the obsolete credential migration, land here).
    extra: dict = field(default_factory=dict)
    # Marks entries appended by ``_apply_user_resources`` from the DB. The
    # web listing endpoint skips these so post-delete in-memory staleness
    # cannot resurface a removed row as "managed=config".
    from_db: bool = field(default=False, repr=False, compare=False)
    # Set by the TOML/DB loaders so the migration step can construct obsolete
    # types in flight (it absorbs their credentials into the secrets table
    # and then drops the rows). Tests that bypass load_config see the guard.
    _allow_obsolete: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._allow_obsolete:
            return
        from . import db as _db
        if self.type in _db._OBSOLETE_RESOURCE_TYPES:
            raise ValueError(
                f"ResourceConfig type {self.type!r} was retired (modules "
                f"refactor or Resources sunset). Live data flows through "
                f"is_module_enabled (feeds, money, location), the encrypted "
                f"secrets table (karakeep, monarch, overland), or workspace "
                f"conventions (todo/reminders/notes). Update the fixture or "
                f"pass _allow_obsolete=True if this is a load-time migration "
                f"path."
            )


@dataclass
class UserConfig:
    """Per-user configuration."""
    display_name: str = ""  # friendly name for prompts
    full_name: str = ""  # on mail written as the user; "" = display_name
    email_addresses: list[str] = field(default_factory=list)  # for email-to-user mapping
    sms_phone_number: str = ""  # operator-bound E.164 identity for the SMS surface
    timezone: str = ""  # IANA name; '' never chosen, read as UTC (#978)
    # Built from `briefing_configs` rows by `_apply_user_briefings`, never from TOML.
    briefings: list[BriefingConfig] = field(default_factory=list)
    # The retired `[users.X.briefings]` entries: the one-time import's input, and
    # the source of config-authored `blocks` for a row of the same name.
    legacy_briefing_seeds: list[BriefingConfig] = field(default_factory=list)
    resources: list[ResourceConfig] = field(default_factory=list)
    log_channel: str = ""  # Talk room token for verbose task execution logs
    alerts_channel: str = ""  # Talk room token for confirmations and alerts
    max_foreground_workers: int = 0  # per-user fg worker override (0 = use global default)
    max_background_workers: int = 0  # per-user bg worker override (0 = use global default)
    disabled_skills: list[str] = field(default_factory=list)  # skills to exclude from selection
    trusted_email_senders: list[str] = field(default_factory=list)  # patterns for trusted senders
    quiet_email_senders: list[str] = field(default_factory=list)  # patterns whose mail is filed silently (no task)
    disabled_modules: list[str] = field(default_factory=list)  # modules to disable (default-on otherwise)
    correspondent_scopes: list[str] = field(default_factory=list)  # what a correspondent's turn keeps beyond the default
    routing: dict[str, str] = field(default_factory=dict)  # purpose -> output_target descriptor
    default_destination: str = "talk"  # fallback delivery descriptor
    # Outbound approval policy: "" (unset — follow [email]
    # outbound_approval_default, never below the floor) | off | outside_threads
    # | untrusted | all.
    # Unset rather than a concrete value so that raising the default or the
    # floor reaches every user who never touched it.
    outbound_approval: str = ""
    # "" (unset) | on | off, resolved by istota.mail.correspondence. Unset
    # answering follows [email] answer_unknown_senders_default; unset
    # correspondent_user_md is on unless answering resolves on.
    answer_unknown_senders: str = ""
    correspondent_user_md: str = ""
    # model[:effort] the turns for this user's mail run on; "" is the
    # deployment's own. Resolved by istota.mail.correspondence.
    mail_model: str = ""
    # Who reads for an account nobody signs in to. A seed for the profile row,
    # which is what istota.notifications.keepers reads.
    answers_to: str = ""
    answers_to_room: str = ""
    send_from_own_address: bool = False
    # How an external-origin turn renders in web chat: full | collapsed | hidden.
    # Body only — the turn itself is always in the transcript, because a bot
    # answer with no question above it is the defect the inbound mirror exists
    # to fix (ISSUE-136).
    external_turn_display: str = "collapsed"
    default_briefings: bool = True  # Legacy migration input; delivery preferences live on the group.
    briefing_email_html: bool = True  # briefing email as multipart/alternative (HTML + plain)
    timezone_follow_location: bool = False  # follow the GPS timezone on travel (opt-in; ISSUE-096)
    show_nav_unread_badges: bool = False
    chat_read_on_view: bool = True  # rows seen in web chat's All/Unread/Starred mark read
    push_chat_alerts: str = "alerts"
    push_preview: bool = True
    push_inbox_categories: dict[str, bool] = field(default_factory=dict)
    # The KDBX credential vault, operator-set. Empty means this user's vault is
    # whatever their `{bot_dir}/vault/` folder holds, which is the ordinary
    # route and is every user by default; a relative path resolves under
    # `{workspace}/Users/{user_id}` and an absolute one must resolve outside
    # `workspace_path` entirely (`storage.resolve_user_vault_path`).
    #
    # **It is the first of `storage.vault_location_for`'s four rules and it
    # wins**, so read it through `Config.vault_path_for` rather than off this
    # object — one accessor is what lets the resolution order change in one
    # place, and `tests/test_vault_removal.py` sweeps `src/` for the
    # attribute and permits it in this module alone.
    #
    # **Not in `user_profiles`, and that is a security control rather than a
    # placement.** Every other per-user scalar above is overlaid from that table
    # by `_apply_user_profiles`, and it is writable by anything that grows a
    # profile-writing verb. This one selects which file the daemon decrypts with
    # a key it holds, so it may not be settable by anything downstream of a
    # task; `tests/test_secrets_vault.py::TestTheProfileTableGuard` holds the
    # absence from `user_profiles`' column set and from the overlay. What a
    # *user* may set is a filename out of their own folder, which is a name in
    # the reserved `_vault_file` KV namespace and cannot be a path at all.
    #
    # The **absolute** form is settable here and nowhere else: it is checked
    # against the trees a sandbox binds read-write rather than against one
    # user's own directory, which is the right question for a path an operator
    # wrote and not a line a user may put themselves on the far side of. The
    # settings card offers no path field, so the question is unaskable there.
    vault_path: str = ""


@dataclass
class MemorySearchConfig:
    """Memory search configuration."""
    enabled: bool = True
    auto_index_conversations: bool = True
    auto_index_memory_files: bool = True
    auto_recall: bool = False  # BM25 search using task prompt as query
    auto_recall_limit: int = 5  # max results for auto-recall
    # ISSUE-109 #1 — half-life (days) for recency decay applied to recall
    # results so a dense old cluster can't dominate on mass. 0 = no decay.
    recency_half_life_days: float = 180.0


@dataclass
class PlaybooksConfig:
    """Learned-playbook (procedural memory) configuration (Part B).

    A playbook is a per-user markdown procedure distilled by the sleep cycle
    from a successful multi-step task, recalled by relevance through the memory
    search path. Off by default; the master gate is ``enabled``.
    """
    enabled: bool = False           # master gate for Part B
    recall_limit: int = 3           # top-K playbooks injected per task
    min_tool_calls: int = 4         # a task must use >= this many tools to qualify
    retention_days: int = 90        # 0 = keep forever; >0 = age-prune by last-use
    max_chars: int = 0              # 0 = share the global max_memory_chars budget


@dataclass
class AssignmentsConfig:
    """`[assignments]`: goals Istota carries across days (`.claude/rules/assignments.md`).

    The lane's worker caps, the deployment ceilings every charter is held to,
    and the host's pause thresholds.
    """
    max_workers: int = 2                      # instance-wide assignment lane
    user_max_workers: int = 1                 # per-user share of the lane
    max_active_per_user: int = 3              # non-terminal, non-draft assignments per user
    max_cost_usd_per_assignment: float = 50.0
    max_wakes_per_assignment: int = 500
    min_wake_interval_minutes: int = 15       # floor between wakes
    stall_wakes: int = 3                      # wakes with no progress signal before a pause
    failure_wakes: int = 3                    # failed wakes in a row before a pause
    budget_low_fraction: float = 0.75         # spend fraction that raises budget_low
    scratchpad_prompt_chars: int = 24000
    history_prompt_chars: int = 12000


@dataclass
class ReviewConfig:
    """`[developer.review]` — the code_review CLI's model, caps and budget.

    Distinct from `skills.code_review.engine.ReviewConfig`, which carries only
    the caps and budget the engine works from. Keeping them apart is what lets
    every engine function be tested without importing this module; the CLI
    builds the engine's from this one.

    Defaults are chosen so an operator who sets nothing gets a working review on
    a repository they have already enabled `[developer]` for. `enabled = false`
    is the off switch — there is no separate feature flag, because the skill is
    already gated by `developer.enabled` and an admin check.
    """

    enabled: bool = True
    # A role alias. A `:effort` modifier is honoured: the CLI splits it off
    # with `split_effort` and passes it as `BrainRequest.effort`, because
    # `resolve_model_name` strips the modifier and keeps only the base, so a
    # value handed to it whole would silently run at default effort. Was
    # `bughunt_model`; `_review_section` reads the old name when this is unset.
    model: str = "smart:high"
    # Files the reviewer may read beyond the changed ones. 0 or less is read as
    # the default with a warning: "no files" would turn the reviewer back into
    # a text-only one by configuration.
    file_budget: int = 8
    # The reviewed commit's tree, written for the reviewer to read. Over the
    # total, the files least related to the change are left out; over the
    # per-file cap, a file is left out whatever it is.
    snapshot_max_bytes: int = 104_857_600
    snapshot_max_file_bytes: int = 2_097_152
    max_diff_chars: int = 200_000
    # The reviewer's own wall-clock budget.
    #
    # 480 rather than 120 (ISSUE-448): 240 was measured killing a `smart:high`
    # reviewer on every real diff. The two errors are not symmetric: a budget
    # that is too large costs wall time on a reviewer that was going to fail
    # anyway, while one that is too small guarantees the call is paid for and
    # discarded. So this is set generously and bounded by the proxy ceiling
    # rather than tuned.
    timeout_seconds: int = 480
    # Review runs per task. A run charges 1 whatever it spent: the reformat
    # call for an unparseable answer rides on the run that provoked it, because
    # a run that spends its calls and parses nothing must still charge, or a
    # reviewer stuck answering in prose loops past a cap that never moves.
    # Guard refusals and breaker skips are free. 0 or less permits no reviews
    # at all rather than reading as "unlimited"; use `enabled = false` to
    # switch the feature off. At the cap the review degrades to `skipped`
    # rather than erroring, because a blocking cap would stop a task that had
    # already finished its work from landing it.
    max_calls_per_task: int = 8


#: The commands the container backend fronts with a shim. Named, never
#: inferred, and two absences are deliberate.
#:
#: ``python3`` is not here: the sandbox launches its own network bridge as
#: ``python3 {bridge_path}`` inside the namespace, several recipes in
#: ``developer/skill.md`` parse forge output with ``python3 -c``, and the exec
#: client is itself a Python script. Shimming it routes all three into a
#: container that has none of them.
#:
#: ``make`` is not here either, and that one is a routing argument rather than
#: a plumbing one. Shimming a *driver* inverts routing for everything beneath
#: it: once ``make`` runs in the container, nothing it invokes routes back,
#: because the shim directory exists only in the sandbox's ``PATH``. A Makefile
#: calling ``git``, ``gh``, ``python3`` or ``istota-skill`` would get the
#: container's copies — no credential helper, no forge policy wrapper, possibly
#: no interpreter. Left on the host, each ``npm`` or ``cargo`` it invokes routes
#: individually, which is the correct semantics; it breaks only where a Makefile
#: calls ``./node_modules/.bin/foo`` by path, which is loud and narrow. The key
#: is configurable for an operator who knows their Makefiles.
DEFAULT_SHIM_COMMANDS: tuple[str, ...] = (
    "npm", "npx", "pnpm", "yarn", "node",
    "uv", "uvx", "pip", "pip3",
    "cargo", "rustc", "rustup",
    "go", "bundle", "gem",
)

#: Labels for where development work runs. **Derived, never configured** —
#: see :func:`container_backend`. They were the values of a
#: ``[developer.container] backend`` key, which is retired: a deployment could
#: hold ``[devbox] enabled = true`` alongside ``backend = "none"``, which
#: offered the model a devbox skill whose every verb refused, and the reverse
#: pairing asked the developer skill to reach a container the role never built.
#: Neither is a shape anyone wants, so the pair is now one switch.
CONTAINER_BACKEND_NONE = "none"
CONTAINER_BACKEND_DEVBOX = "devbox"
CONTAINER_BACKENDS = (CONTAINER_BACKEND_NONE, CONTAINER_BACKEND_DEVBOX)


@dataclass
class ContainerConfig:
    """``[developer.container]`` — where project code builds and runs.

    A **deploy-time** choice, not a runtime one. Within a deployment there is
    exactly one place a build happens, which is what keeps the property a
    per-command fallback would cost: nothing on the host ever consumes an
    environment the container built, so no parity rule has to hold.

    **Whether** the commands in ``shim_commands`` are routed into the user's
    devbox over the exec transport is not settable here. It is derived, by
    :func:`container_backend`, from ``[devbox] enabled`` together with
    ``developer.enabled`` and a non-empty ``developer.repos_dir``. This table
    configures the transport; it does not decide that there is one.

    **It is not, however, "nothing changed".** ``developer.repos_dir`` became a
    per-user root in the same change, and that applies on every backend —
    including this one — because it is what closes cross-user worktree access
    rather than anything to do with containers. An upgraded host has to move its
    existing clones down a level (the Ansible role does it) before the developer
    skill can see them again.

    ``exec_socket_dir`` is the **parent**; the socket is
    ``{exec_socket_dir}/{user_id}/exec.sock``, and only the per-user
    subdirectory is ever mounted into a container — mounting the parent would
    put every user's socket in every user's container, which is arbitrary
    command execution against another user's repositories.
    """
    exec_socket_dir: str = "/run/istota-exec"
    # The client's connect budget, and the only timeout on the connect path.
    connect_timeout_seconds: float = 5.0
    # Server-side backstop reap for a connection with no traffic in either
    # direction. Deliberately longer than most values of
    # `scheduler.task_timeout_minutes`, so in practice it only ever fires on an
    # orphan whose task is already gone. That is the right shape for a backstop:
    # do not "fix" it to something aggressive enough to kill a long link step.
    idle_timeout_seconds: int = 3600
    shim_commands: list[str] = field(
        default_factory=lambda: list(DEFAULT_SHIM_COMMANDS)
    )


@dataclass
class DeveloperConfig:
    """Developer skill configuration for git and the forges of `forge_cli.FORGES`."""
    enabled: bool = False
    # Base directory for repo clones/worktrees. **A per-user root**: the daemon
    # derives `{repos_dir}/{user_id}` (`executor.get_user_repos_dir`) and
    # everything that scopes a task — the bwrap bind, the native file-tool write
    # root, the `DEVELOPER_REPOS_DIR` the developer skill's `setup_env` emits,
    # `git_remote_scrub` — is handed that
    # rather than this. One rule closing three holes: a devbox mounting the
    # global root would give user B write access to user A's worktrees; a
    # user with a devbox who may not develop would reach past the bwrap bind
    # through the transport; and a shared uv cache under it would re-create the
    # cross-user unpacked-wheel path `resolve_sandbox_cache_dir` was written to
    # remove.
    repos_dir: str = ""
    gitlab_url: str = "https://gitlab.com"
    gitlab_token: str = field(default="", repr=False)  # retired: copied once to the users' own accounts
    gitlab_username: str = ""     # GitLab username for HTTPS auth
    gitlab_default_namespace: str = ""  # Default namespace for resolving short repo names (e.g., "myorg")
    # The reviewer `glab mr create --reviewer` is given. It resolves by
    # username, so this is a username (ISSUE-289).
    gitlab_reviewer: str = ""     # GitLab username to assign as MR reviewer
    # The same person's numeric user id. Nothing reads it: it is here because
    # operators have it recorded, the REST paths that want it may come back,
    # and dropping the key would silently discard the value on the next
    # Ansible run. Its name was the whole bug — it used to be the field the
    # skill consumed, so operators dutifully put a number where `glab` needed
    # a name and every MR opened unassigned.
    gitlab_reviewer_id: str = ""  # GitLab numeric user id, recorded not consumed
    github_url: str = "https://github.com"
    github_token: str = field(default="", repr=False)  # Personal access token (repo scope recommended)
    github_username: str = ""     # GitHub username for HTTPS auth (defaults to x-access-token if empty)
    github_default_owner: str = ""  # Default org/user for resolving short repo names
    github_reviewer: str = ""     # GitHub username to request as PR reviewer
    # Gitea or Forgejo, which has no public default. An account of the user's own
    # fills in the four below the address; a file cannot (`_NOT_CONFIGURATION`).
    gitea_url: str = ""
    gitea_token: str = field(default="", repr=False)
    gitea_username: str = ""
    gitea_default_owner: str = ""
    gitea_reviewer: str = ""
    # Set by the loader from [private_hosts]: the private addresses a user's own
    # Git account may name, in Settings > Connections. The forge URLs above need no
    # grant, each on its own port.
    private_hosts: list[str] = field(default_factory=list)
    author_credit: str = ""       # Appended to every commit message (e.g., "Co-Authored-By: Name <email>")
    # Forge CLI wrapper (src/istota/sandbox/forge_cli.py). The real `gh`, `glab`
    # and `tea` run behind a wrapper that injects the token and checks the argv
    # against a policy. The policy is code-owned rather than config-owned because it
    # is a safety default, not a preference; these two knobs extend and
    # puncture it. Entries are written as they would be typed —
    # "gh repo view" — and an entry with no binary name applies to all.
    forge_cli_extra_denied: list[str] = field(default_factory=list)
    # Removes a baseline entry. Documented as turning off an accident guard,
    # because that is what it does. An entry matching no baseline rule and no
    # forge_cli_extra_denied entry is warned about at startup: a hatch that
    # silently stopped matching reads exactly like one that is still open.
    forge_cli_permit: list[str] = field(default_factory=list)
    # Where the wrapper execs the real binary. The Ansible role renders these
    # from what it installed (the Debian archive puts both in /usr/bin); these
    # defaults are the conventional manual-install location for everything
    # else. Neither is authoritative — `developer._resolve_real_bin` falls back
    # when the configured path does not exist, so a host whose code and
    # config.toml are out of step still works: first to the location the docker
    # image installs (`/usr/local/lib/istota_forge/`, off PATH so the wrapper
    # stays the only one resolvable by name), then to the daemon's own PATH.
    # The docker entrypoint also renders these two keys, but only on a first
    # boot with a fresh volume, which is why the probe exists rather than the
    # rendered value being relied on.
    gh_bin_path: str = "/usr/local/bin/gh"
    glab_bin_path: str = "/usr/local/bin/glab"
    tea_bin_path: str = "/usr/local/bin/tea"
    # Devbox credential proxy. See src/istota/devbox/proxy.py + the
    # `devbox-credential-proxy` spec for the design. For a user in
    # [devbox] forge_users it answers two things for the container: a git
    # credential and, for `gh` / `glab`, the forge token. Both are the raw
    # token of that user's own account. Everyone else's socket has none to give.
    # Every devbox gets the name and email for its user's commits from it.
    devbox_proxy_enabled: bool = True
    devbox_proxy_socket_dir: str = "/var/run/istota"
    devbox_proxy_audit_log: str = ""   # empty = journal only; set to a path for file fan-out
    # Worktree reaping (ISSUE-288, src/istota/maintenance/worktree_reaper.py). Nothing used
    # to remove a task's worktree, so `repos_dir` accumulated gigabyte
    # checkouts with no owner. The sweep runs from the *scheduler*, on
    # `scheduler.worktree_reap_interval` — not from the developer skill's
    # `setup_env`, because `dispatch_setup_env_hooks` calls every skill's hook
    # whatever the task selected, so a sweep there fired before every Talk
    # reply, cron job and heartbeat tick. It removes only a worktree that is
    # clean, unlocked, idle for the retention window and carrying no commit
    # that is not already upstream.
    worktree_reap_enabled: bool = True
    # Hours of no activity before a worktree is a candidate. This is what
    # protects a *concurrently running* task: tasks for one user run in
    # parallel and none knows the others exist, so recent activity is the only
    # evidence available that a checkout is in use. Clamped to a one-hour
    # floor — a shorter window reaps the checkout a task is still setting up.
    worktree_retention_hours: float = 24.0
    review: ReviewConfig = field(default_factory=ReviewConfig)
    container: ContainerConfig = field(default_factory=ContainerConfig)


@dataclass
class LocationReceiverConfig:
    """Location receiver (Overland GPS) configuration."""
    enabled: bool = False
    webhooks_port: int = 8765
    accuracy_threshold_m: float = 100.0  # drop pings with accuracy worse than this from place matching
    visit_exit_minutes: float = 5.0       # continuous "away" time before a visit is closed
    reconcile_enabled: bool = True         # re-derive closed visits from pings periodically
    reconcile_lookback_hours: float = 6.0  # reconcile pings within this window
    reconcile_buffer_minutes: float = 10.0  # don't reconcile pings newer than this (safety margin)
    reconcile_grace_minutes: float = 10.0  # time away before an unassigned ping closes a visit
    reconcile_min_pings: int = 3            # minimum at-place pings to count as a visit
    reconcile_min_dwell_sec: int = 60       # minimum duration (sec) to count as a visit


@dataclass
class WebChatConfig:
    """In-app web chat surface (``[web.chat]``).

    Always-on companion to Talk — there is no per-user opt-out. Knobs cap
    prompt size, attachment size, and the per-user message rate; the poll
    intervals tune the SSE generator cadence and the client polling fallback.
    """
    max_prompt_chars: int = 32000
    max_attachment_mb: int = 25
    # `weba` is what the composer's voice-message button names a Chrome/Firefox
    # recording (audio/webm; iOS records audio/mp4, which we name `.m4a`). Not
    # `webm`: Nextcloud maps that to video/webm and runs its movie previewer on
    # every voice note (ISSUE-830). Audio lands as an ordinary attachment and
    # is transcribed by `executor._pre_transcribe_attachments` on the way into
    # the prompt.
    #
    # `heic` is what an iPhone photo actually is. The mobile shell's gallery
    # picker re-encodes to JPEG so one normally never arrives, but that is the
    # picker's behaviour rather than a guarantee — a HEIC dragged in from a Mac,
    # or a shell whose picker changed underneath it, would otherwise be refused
    # for its extension with no hint that the format was the problem.
    attachment_extensions: list[str] = field(default_factory=lambda: [
        "pdf", "png", "jpg", "jpeg", "heic", "webp", "gif", "txt", "md",
        "csv", "wav", "mp3", "m4a", "ogg", "webm", "weba", "docx", "xlsx",
    ])
    rate_limit_messages: int = 30
    rate_limit_window_seconds: int = 300
    sse_poll_interval_ms: int = 200
    client_poll_interval_ms: int = 1500
    # Live room-event stream (GET /chat/stream). One user-scoped SSE connection
    # per open tab carries every room the user is a member of, so a Talk turn /
    # routed alert / background-room message reaches the browser in about a
    # second instead of riding a 5s client poll.
    #
    # The server-side poll cadence is deliberately slower than
    # `sse_poll_interval_ms`: these are message-level events, and 200ms would
    # quintuple idle cost for no perceptible gain.
    room_stream_poll_interval_ms: int = 1000
    # SSE comment frame cadence. A session-lived stream can idle for hours; the
    # deployed nginx allows 3600s but a corporate proxy / mobile network drops a
    # silent connection far sooner, and the drop is invisible client-side until
    # data goes missing. Also gives `request.is_disconnected()` a regular chance
    # to observe a vanished client.
    room_stream_keepalive_seconds: int = 20
    # Server-side resource guard (the "gap threshold"). A far-behind cursor —
    # `?since_id=0`, or a tab resumed from suspend — must not dump every message
    # the user can see. `max_batch` is the outer LIMIT that stops the query
    # pulling megabytes; `max_bytes` is an accumulate-and-truncate budget during
    # serialization (a joined assistant row carries `execution_trace`, so row
    # count is a poor proxy for cost). Tripping either emits a `gap` frame and
    # the client reloads instead of replaying the backlog.
    room_stream_max_batch: int = 500
    room_stream_max_bytes: int = 2_000_000
    # Cadence for the per-connection room-metadata diff (rename / model / effort
    # / room added or removed elsewhere). Runs off the message cursor, so it
    # costs one membership join per connection per interval. 0 disables.
    room_stream_room_check_seconds: int = 10
    # Talk→web read-state pull cadence (seconds). At most one Nextcloud
    # conversation-list fetch per user per interval, piggybacked on the web
    # rooms poll. 0 disables the pull (web→Talk push is unaffected). Only
    # active when [web] token_storage = "encrypted" and the web token key
    # is provisioned.
    talk_read_sync_interval: int = 60


def admit_weba(extensions: list[str]) -> list[str]:
    """A list naming `webm` admits `weba` too.

    Web-chat recordings were renamed `.webm` → `.weba` (ISSUE-830), and an
    operator list written before that would otherwise refuse every Chrome or
    Firefox voice note.
    """
    if "webm" in extensions and "weba" not in extensions:
        return [*extensions, "weba"]
    return extensions


@dataclass
class WebMapConfig:
    """Where the map surfaces get their background tiles.

    A seam rather than a literal (ISSUE-334): the location maps used to name
    CARTO's tile host in the frontend bundle, and when CARTO started
    watermarking keyless requests there was no way to change it without a code
    edit. Resolution lives in `istota.webui.map_basemap`, which the web endpoint and
    the `web.basemap` doctor check both read, so the checker cannot pass while
    the map is blank.

    `api_key` is disclosed by construction — MapLibre puts it in the tile URL,
    so it ships to every browser that loads a map. Treat it as public. It is
    accepted here for an operator who prefers one deployment-wide value in
    config; the per-user key set from the location settings page is stored in
    the encrypted `secrets` table and wins over this one.
    """
    # openfreemap (default, keyless) | carto | osm | custom.
    provider: str = "openfreemap"
    # carto only. Public — it travels in the tile URL to every browser.
    api_key: str = ""
    # custom only: MapLibre style URLs the operator serves themselves. One is
    # enough; it then covers both themes.
    dark_style: str = ""
    light_style: str = ""
    attribution: str = ""


WEB_AUTH_METHODS = ("nextcloud", "email", "local_code", "none")


def local_login_hosts(hostname: str) -> frozenset[str]:
    """The ``Host`` values a ``local_code`` install answers at, from ``[site] hostname``.

    Only ``localhost`` with an explicit port qualifies (``localhost:8181``).
    The install then answers at both loopback names on that port, a page at
    each posting to its own alone (`webui.origin.request_origin`); empty for
    any other hostname. Port 80 also admits the bare names, which is how a
    browser sends them.
    """
    name, sep, port = hostname.strip().lower().rpartition(":")
    if not sep or name != "localhost":
        return frozenset()
    if not (port.isascii() and port.isdigit()) or port.startswith("0") or not 0 < int(port) < 65536:
        return frozenset()
    return _loopback_hosts(int(port), ("localhost", "127.0.0.1"))


def loopback_address(hostname: str) -> str:
    """The ``host:port`` to open for ``hostname``: ``127.0.0.1`` in place of ``localhost``.

    ``localhost`` may resolve to ``::1`` first, where a local install does not
    listen and another program can. Any other hostname, and one without a
    port, is returned as it is.
    """
    return f"127.0.0.1:{hostname.rpartition(':')[2]}" if local_login_hosts(hostname) else hostname


def is_loopback_hostname(hostname: str) -> bool:
    """Whether ``[site] hostname`` names this machine alone, port or no port.

    Such an install is served over plain http, and is the only one that may
    name a ``public_hostname`` beside it. ValueError for an unparsable one.
    """
    # A bare `::1` has no name to urlsplit, and is taken as written.
    return (urlsplit(f"//{hostname}").hostname or hostname) in ("localhost", "127.0.0.1", "::1")


_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def public_hostname_refusal(name: str) -> str | None:
    """Why ``[site] public_hostname`` cannot be ``name``, or None when it can.

    A bare DNS name of two labels or more, in any case. It decides which
    requests are trusted, so nothing is trimmed or repaired.
    """
    if not name.isascii():
        return "write an internationalized name in its xn-- form"
    labels = name.lower().split(".")
    if len(name) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in labels):
        return "it must be a bare DNS name such as istota.example.com, with no scheme, port or path"
    if labels[-1] == "localhost":
        return "it is a loopback name"
    # A browser reads a name whose last label is a number as an IPv4 address.
    if not labels[-1][0].isalpha():
        return "it must be a name and not an IP address"
    if len(labels) < 2:
        return "it must have a domain, as in istota.example.com"
    return None


SITE_TUNNELS = ("cloudflare",)
"""``[site] tunnel`` values besides empty, which is a front the person runs."""


VITE_DEV_PORT = 5173
"""The Vite dev server's port, `DEV_PORT` in `web/vite.config.ts` (held equal by
`tests/test_no_auth_web_mode.py`). Its pages may post to a no-auth listener."""


def no_auth_hosts(port: int) -> frozenset[str]:
    """The ``Host`` values an ``auth = "none"`` listener answers at.

    The ``local_code`` rule applied to the port ``istota serve`` bound, with
    ``[::1]`` added because serve may bind it. There is no ``[site] hostname``
    to derive from: a development config names none.
    """
    return _loopback_hosts(port, ("localhost", "127.0.0.1", "[::1]"))


def no_auth_origins(port: int) -> frozenset[str]:
    """The ``Origin`` authorities a no-auth listener accepts a POST from: its own
    and the Vite dev server's, which proxies the API to it."""
    return no_auth_hosts(port) | no_auth_hosts(VITE_DEV_PORT)


def _loopback_hosts(port: int, names: tuple[str, ...]) -> frozenset[str]:
    hosts = {f"{name}:{port}" for name in names}
    if port == 80:
        hosts |= set(names)
    return frozenset(hosts)

WEB_TOKEN_STORAGE_MODES = ("ephemeral", "encrypted")

LOGGING_OUTPUTS = ("console", "file", "both")

BRAIN_KINDS = ("claude_code", "native")
"""Every brain kind ``make_brain`` builds. ``brain.KNOWN_BRAIN_KINDS`` is this.

Here rather than in :mod:`istota.brain` so the config's own vocabulary does
not import the brain package onto the config-load path.
"""

SPEECH_GATE_MODES = ("off", "mention", "classifier")
"""``[speech_gate] mode`` values. ``rooms.speech_gate.MODES`` is this."""


def normalize_auth_methods(raw: object, *, kind: str = "discarded") -> list[str]:
    """Normalize configured login methods; no-auth is always exclusive.

    ``kind`` is how a dropped method is reported: ``discarded`` for the file,
    ``warning`` for ``ISTOTA_WEB_AUTH``, which no edit of the file can fix.
    """
    path = ("web", "auth")
    if isinstance(raw, str):
        values = raw.split(",")
    elif isinstance(raw, list):
        values = raw
    else:
        report_problem(kind, path, "[web] auth is not a list of methods; ignoring it")
        return []
    methods = []
    for value in values:
        if not isinstance(value, str):
            report_problem(kind, path, "[web] auth contains a non-string method; ignoring")
            continue
        method = value.strip().lower()
        if not method:
            continue
        if method not in WEB_AUTH_METHODS:
            report_problem(kind, path, "[web] auth contains unknown method %r; ignoring", method)
            continue
        if method not in methods:
            methods.append(method)
    if "none" in methods and len(methods) > 1:
        report_problem(
            kind, path,
            "[web] auth method 'none' is exclusive; dropping %s",
            ", ".join(method for method in methods if method != "none"),
        )
        return ["none"]
    return methods


@dataclass
class WorkspaceWebConfig:
    max_upload_mb: int = 100


@dataclass
class WebConfig:
    """Authenticated web interface configuration.

    Auth uses Nextcloud's built-in OAuth2 provider (no extra NC apps required).
    Auth-only flow: code exchange → identity check via OCS → discard token.
    """
    enabled: bool = False
    port: int = 8766
    # Enabled login methods. "none" is exclusive and requires the direct
    # local launcher on loopback. Overridable by ISTOTA_WEB_AUTH.
    auth: list[str] = field(default_factory=lambda: ["nextcloud"])
    workspace: WorkspaceWebConfig = field(default_factory=WorkspaceWebConfig)
    auth_enrol_ttl_hours: int = 168
    auth_reset_ttl_hours: int = 1
    auth_sign_in_code_ttl_minutes: int = 10
    auth_step_up_ttl_minutes: int = 10
    # Days from sign-in to the next one, however often the session is used.
    auth_session_max_days: int = 30
    auth_min_password_length: int = 12
    # After the password, a browser the user never signed in from is asked for a
    # mailed code. Not asked where the install cannot mail.
    auth_new_browser_code: bool = False
    auth_throttle_window_seconds: int = 900
    auth_throttle_max_email: int = 10
    auth_throttle_max_ip: int = 30
    trusted_proxy_hops: int = 0
    auth_mail_link_max_email: int = 3
    # Confirmation codes a signed-in user may be mailed per hour, apart from
    # the public forms' per-address budget above.
    auth_step_up_mail_max: int = 20
    # `oauth2_provider` is the user-facing NC URL — what the browser hits to
    # authorize. `oauth2_token_endpoint` and `oauth2_userinfo_endpoint` are
    # server-to-server; in Docker they typically point at the internal
    # service URL while `oauth2_provider` points at the host-mapped URL.
    # Empty endpoint overrides default to derivations from `oauth2_provider`.
    oauth2_provider: str = ""
    oauth2_client_id: str = ""
    oauth2_client_secret: str = ""
    oauth2_token_endpoint: str = ""
    oauth2_userinfo_endpoint: str = ""
    oauth2_redirect_uri: str = ""       # explicit override; otherwise from [site]
    # "ephemeral" (default): the OAuth pair is discarded after login.
    # "encrypted": retain it in web_user_tokens, encrypted with the web-only
    # ISTOTA_WEB_TOKEN_KEY — enables post-as-user Talk mirroring + read sync.
    # The Docker path renders "encrypted" instead, because it is the one shape
    # that mints ISTOTA_WEB_TOKEN_KEY for itself; every other shape leaves that
    # key to the operator and so cannot assume it exists (ISSUE-430).
    token_storage: str = "ephemeral"
    session_secret_key: str = ""
    # Byte cap on a profile-picture upload, in KB. Enforced twice by the avatar
    # routes — on the declared Content-Length before the body is read, and
    # again on the running total as the stream arrives — because
    # `UploadFile.read()` materializes whatever nginx let through, and nginx is
    # sized for a Files upload (101 MB), not for a 192px avatar. The two
    # limits are different numbers on purpose and neither substitutes for the
    # other.
    max_avatar_kb: int = 4096
    # Whether the scheduler imports users' Nextcloud profile pictures at all.
    # Only a *custom* avatar is ever imported: Nextcloud generates a coloured
    # letter for a user who has set none, and importing that would swap our own
    # initial chip for Nextcloud's version of the same idea, with nothing
    # downstream able to tell them apart. Inert on a local storage backend,
    # where there is no Nextcloud to ask.
    avatar_import_from_nextcloud: bool = True
    chat: WebChatConfig = field(default_factory=WebChatConfig)
    map: WebMapConfig = field(default_factory=WebMapConfig)

    def __post_init__(self) -> None:
        self.auth = normalize_auth_methods(self.auth) or ["nextcloud"]

    def has_method(self, name: str) -> bool:
        return name in self.auth


@dataclass
class SiteConfig:
    """The names the web app answers at.

    ``hostname`` is where the install itself is served: a public DNS name, or
    ``localhost:<port>`` on a local one. Such a local install may also answer
    at ``public_hostname``, through a tunnel or a front in front of it. What a
    request is held to follows the name it came in at, and a link is written
    with `webui.origin.external_origin`; an id that others keep uses
    ``link_hostname``.

    The agent-writable static web root (``enabled`` / ``base_path``) was
    removed in ISSUE-194: a publicly-served directory the agent could write
    to with an ordinary ``cp`` was an outbound egress channel the
    confirmation model classified as a benign local write, so any private
    data the agent could read could be published to a public URL without
    tripping a gate. Serving static assets is now entirely outside istota.
    """
    hostname: str = ""        # e.g. "istota.example.com"
    public_hostname: str = "" # a bare DNS name, only beside a loopback hostname
    tunnel: str = ""          # "cloudflare", or "" for a front of the person's own

    @property
    def link_hostname(self) -> str:
        """The name this install is known by: the public one when there is one."""
        return self.public_hostname or self.hostname


@dataclass
class TwilioSmsConfig:
    account_sid: str = ""
    auth_token: str = ""
    api_key_sid: str = ""
    api_key_secret: str = ""
    messaging_service_sid: str = ""


@dataclass
class TelnyxSmsConfig:
    api_key: str = ""
    public_key: str = ""
    messaging_profile_id: str = ""


@dataclass
class SmsConfig:
    enabled: bool = False
    provider: str = "twilio"
    service_numbers: list[str] = field(default_factory=list)
    default_sender_number: str = ""
    max_segments: int = 6
    request_timeout_seconds: int = 10
    twilio: TwilioSmsConfig = field(default_factory=TwilioSmsConfig)
    telnyx: TelnyxSmsConfig = field(default_factory=TelnyxSmsConfig)


@dataclass
class WhatsAppTemplateConfig:
    """The one approved utility template a paid deployment may send.

    Off by default and valid only under ``billing_policy = "allow_paid"``: a
    template is a billed, reviewed, language-specific Meta account object that
    Meta may pause or reclassify, so istota neither creates one nor guesses at
    its category, language or wording.
    """
    enabled: bool = False
    name: str = ""
    language: str = "en_US"


@dataclass
class WhatsAppCloudConfig:
    """``[whatsapp.cloud]`` — everything Meta's hosted Cloud API needs.

    Every field here was flat on ``[whatsapp]`` before the surface gained
    adapters, and a config still writing them there is read as this block; see
    :func:`_migrate_whatsapp_flat`.

    ``graph_api_version = ""`` means the version pinned by the installed PyWa
    release. An explicit value exists for a controlled migration, not for
    permanently avoiding an API upgrade.

    ``billing_policy`` is the only field in the tree that decides whether a
    send can ever cost money, which is why an unrecognised value fails the
    config load in both directions rather than resolving to a default.

    ``business_timezone`` and ``request_timeout_seconds`` are here rather than
    on the parent for the reason the ids are: the first is the calendar the
    *metered* monthly quota's month is computed in, and the second is the Graph
    API HTTP timeout. Neither means anything to an adapter that is not Meta's.
    """
    waba_id: str = ""
    phone_number_id: str = ""
    access_token: str = ""
    app_secret: str = ""
    verify_token: str = ""
    graph_api_version: str = ""
    business_timezone: str = "UTC"
    request_timeout_seconds: int = 10
    billing_policy: str = "free_guard"
    monthly_service_attempt_limit: int = 900
    proactive_template: WhatsAppTemplateConfig = field(
        default_factory=WhatsAppTemplateConfig,
    )


@dataclass
class WhatsAppBaileysConfig:
    """``[whatsapp.baileys]`` — the little a paired WhatsApp Web session needs.

    Every field defaults to empty and is resolved at use rather than here:
    ``session_dir`` to ``{db_path.parent}/whatsapp/whatsapp-baileys-session``,
    ``library_version`` to whatever the shipped sidecar pins, and
    ``sidecar_command`` to the shipped Node program if this install can find
    one. **None is a credential and none belongs in**
    ``_WHATSAPP_PROVIDER_FIELDS`` — the credential is the paired session on
    disk, so a defaulted field here would make the provider look configured on
    every deployment and be kept as a callback-only adapter on a Cloud one.

    ``sidecar_command`` is the argv the daemon spawns, split by shell rules and
    **not** run through a shell. Empty has two meanings that resolve to the
    same behaviour and are worth telling apart: on a deployment that runs the
    sidecar as its own unit or compose service, the daemon should spawn
    nothing and merely listen — the shape ``BaileysBridge`` calls
    ``sidecar_argv=()`` — while on a checkout it resolves to the program in
    the tree. Set it explicitly where the sidecar is installed somewhere this
    cannot guess.

    The four ``pairing_*`` / ``restart_*`` keys configure re-pairing from the
    admin web UI. ``pairing_enabled`` is the operator's off switch and **gates
    the routes and nothing else**: the ``whatsapp-pairing`` scheduler gate
    stays on ``baileys_bridge_wanted`` alone, because ``istota whatsapp pair``
    writes the same request row and depends on the same poll — so gating the
    poll here would silently disable the CLI on the shape where it matters
    most, an operator who turned the web flow off being exactly the one who
    will be on a terminal.

    ``restart_interval_seconds`` is the deployment's declaration that its
    supervisor restarts the sidecar on a fixed interval of about this length.
    It **gates nothing** — it lives in a unit file the daemon never reads, and
    it supplies only the scaling term of
    ``baileys_bridge.sidecar_return_timeout``, so a wrong value costs an
    inaccurate ``sidecar_absent`` deadline rather than permission to act. ``0``
    means undeclared, which is what compose renders, since Docker's sub-second
    backoff is not an interval. Ansible renders it from
    ``istota_whatsapp_baileys_restart_sec``, the same variable that fills
    ``RestartSec=`` in the unit template, so the two cannot disagree.

    **None of these belongs in** ``_WHATSAPP_PROVIDER_FIELDS`` either, and two
    of them have truthy defaults, which is the way that rule could quietly
    break: an always-populated entry there would make this adapter look
    configured on every deployment and be built as a callback-only adapter on
    a Cloud one. That map is an explicit field list rather than a truthiness
    scan over the block, so adding a field here changes nothing —
    ``tests/test_whatsapp_pairing_web.py`` holds the emptiness.
    """
    session_dir: str = ""
    library_version: str = ""
    sidecar_command: str = ""
    pairing_enabled: bool = True
    pairing_window_seconds: int = 300
    pairing_relay_path: str = ""
    restart_interval_seconds: int = 0


@dataclass
class WhatsAppConfig:
    """One WhatsApp business number, reached through one provider.

    ``provider`` names the adapter that sends and receives; see
    ``WHATSAPP_PROVIDER_NAMES``. Each adapter's own settings are its nested
    block, the arrangement ``[sms]`` already has with ``twilio`` and ``telnyx``.

    Three fields stay at this level because they are facts about the surface
    rather than about an adapter: whether it runs at all, which adapter runs
    it, and the number itself — the dedicated line is the same line whichever
    adapter is holding it, which is what lets a deployment switch adapters
    without the conversation token, the bindings or the ledger moving.
    """
    enabled: bool = False
    provider: str = "baileys"
    business_phone_number: str = ""
    # Seconds a member's captionless photo or GIF in a group waits for the
    # sender's next words before it is answered alone; 0 answers it at once.
    group_bare_file_hold_seconds: int = 30
    # A message that reaches us more than this long after it was sent (an
    # outage's backlog) joins one catch-up reply per room; 0 answers each.
    catch_up_after_seconds: int = 600
    cloud: WhatsAppCloudConfig = field(default_factory=WhatsAppCloudConfig)
    baileys: WhatsAppBaileysConfig = field(default_factory=WhatsAppBaileysConfig)


@dataclass
class CaldavConfig:
    """Explicit CalDAV override (``[caldav]``).

    When any field is set, it overrides the value derived from ``[nextcloud]``
    (see ``Config.caldav_*`` properties). Lets a local install point calendar
    at an external CalDAV server (Radicale, Fastmail, Google) without a
    Nextcloud. All-blank (default) → fall back to the NC derivation, so server
    deployments are unaffected.
    """
    url: str = ""
    username: str = ""
    password: str = ""


@dataclass
class NetworkConfig:
    """Network isolation via CONNECT proxy (requires sandbox)."""
    enabled: bool = True  # --unshare-net + proxy; false keeps current open-network behavior
    allow_pypi: bool = True  # add pypi.org + files.pythonhosted.org to allowlist
    extra_hosts: list[str] = field(default_factory=list)  # operator-specific additions


@dataclass
class CredentialBrokerConfig:
    """Credential interception, reveal enforcement and their bounded scans.

    Both switches are on by default. A config that names neither follows the
    boundary they need: off Linux, or with the sandbox or the network proxy
    off, the loader turns the broker off (`_default_broker_to_boundary`), and
    `enforce_reveal` left unnamed follows `enabled`.
    """
    enabled: bool = True
    enforce_reveal: bool = True
    scan_max_bytes: int = 1048576
    leaf_validity_hours: int = 24

    @property
    def reveal_enforced(self) -> bool:
        # Without the broker there are no placeholders, so refusing public
        # reads would only break git, the forge CLIs and `run`.
        return self.enabled and self.enforce_reveal


URL_CHECK_MODES = ("record", "hold")


@dataclass
class OutboundConfig:
    """What happens to a web address that a task put together and that fails a check."""
    url_checks: str = "record"  # "hold" refuses it. A typo reads as "hold".
    url_classifier: bool = False  # a small model may clear one, never a coded private value
    url_classifier_model: str = "classifier"
    url_classifier_timeout_seconds: float = 15.0  # the CLI takes some seconds to start


JOB_REACH_LEVELS = ("limited", "public", "full")


@dataclass
class SecurityConfig:
    """Security hardening configuration."""
    credential_history_days: int = 180
    credential_audit_days: int = 365
    credential_exports_per_day: int = 3
    credential_backup_retention: int = 30
    credential_broker: CredentialBrokerConfig = field(default_factory=CredentialBrokerConfig)
    outbound: OutboundConfig = field(default_factory=OutboundConfig)
    sandbox_enabled: bool = True  # bwrap filesystem isolation per user
    skill_proxy_enabled: bool = True  # proxy skill CLI calls via Unix socket
    skill_proxy_timeout: int = 300  # timeout for proxied skill commands (seconds)
    # Operator overrides of the timeout above, `{skill_name: seconds}`. An entry
    # replaces the value below it for that skill rather than raising it, so the
    # map narrows as readily as it widens (ISSUE-448).
    #
    # **Empty, and the shipped policy is not here**: `code_review` gets its own
    # ceiling from `skill_proxy.DEFAULT_SKILL_TIMEOUTS`. A `dict` field replaces
    # its default rather than merging with it — `config_mapper` hands the
    # operator's table straight through, and Ansible's hash behaviour is replace
    # too — so a shipped entry would be silently dropped by anyone who wrote
    # this table to configure a *different* skill, taking the review's ceiling
    # back to the global and reintroducing the bug the map exists to fix.
    # Naming `code_review` here still overrides the shipped value.
    skill_proxy_timeouts: dict[str, int] = field(default_factory=dict)
    # How long the sandboxed `istota-skill` client waits on the proxy socket
    # before giving up. The one bound the two timeouts above sit under: every
    # skill's budget — the global and a per-skill entry alike — is capped at
    # this minus a 30s margin, so a skill wanting more than that needs this
    # raised too (ISSUE-450). The client cannot read a config from inside the
    # sandbox, so the value is exported as ISTOTA_SKILL_CLIENT_WAIT; the proxy
    # derives its ceiling from this field directly, never from that export,
    # which the model can rewrite.
    skill_client_wait_seconds: int = 600
    # How many shared-credential fetches (`vault_entries`, the user's own KDBX
    # namespace) one task *attempt* may make over the proxy socket. `0` is
    # unlimited and is the only spelling of unlimited — an absent key is this
    # default, never "off", because a key missing from a rendered config.toml
    # must not silently remove the bound.
    #
    # Read by `SkillProxy` alone, and enforced there rather than in the shim
    # the model calls: that program sits in a directory the model can
    # overwrite, and the socket answers a hand-rolled client just as readily.
    # Counts distinct credentials: a name already served this attempt is free
    # to read again (ISSUE-743). Every other request is charged whether or not
    # the name resolves, so probing for absent names is not free; `vault_list`
    # is not counted.
    vault_fetch_limit_per_task: int = 10
    # What one task can make the daemon hold through its proxies (#890). A
    # connection past a limit is refused; a skill past the concurrent limit
    # waits for a slot, inside the client's wait.
    skill_proxy_max_connections: int = 64
    skill_proxy_max_concurrent: int = 8
    skill_proxy_max_output_mb: int = 16
    network_proxy_max_connections: int = 128
    # This is a capability gate: 0 disables model-requested vault writes.
    # Unlike the fetch limit above, it never means unlimited.
    vault_writes_per_task: int = 3
    # Runs of `email alias new` one task attempt may make, refused ones included.
    # 0 is none, as above.
    alias_mints_per_task: int = 3
    # The widest `reach` a scheduled job gets with no approval: "limited", "public" or
    # "full". Past it the job runs limited and asks its owner. A typo reads as "limited".
    scheduled_job_max_unapproved: str = "public"
    wallet_requests_per_task: int = 3
    wallet_fills_per_purchase: int = 3
    wallet_authorization_minutes: int = 30
    # Accept same-uid cross-task exposure of vaults without a working sandbox.
    allow_unsandboxed_multi_user_vaults: bool = False
    passthrough_env_vars: list[str] = field(default_factory=lambda: [
        "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    ])
    # Extra RO bind-mounts inside the sandbox, for co-located services the
    # agent genuinely needs to read. Empty by default: the entry that used to
    # be here ("/srv/app") was added for a co-located moneyman install that no
    # longer exists, and on the reference deployment it contained istota_home
    # — so it exposed the framework DB and every user's module DB to every
    # task. build_bwrap_cmd masks the database directories after applying this
    # list, so a re-added broad path can't undo that, but keep entries narrow.
    sandbox_ro_paths: list[str] = field(default_factory=list)
    # Root of a disk-backed directory for the package managers' caches. Each
    # user gets `{root}/{user_id}`, bound RW into their sandbox. Empty (the
    # default) keeps the pre-ISSUE-305 behaviour: `$HOME/.cache` inside the
    # namespace exists only as a parent directory bwrap created on its own root
    # tmpfs, so a `uv sync` unpacks into RAM that `host_pressure.read_tmpfs_usage`
    # cannot see — the mount lives in the task's namespace and appears in no
    # table the host reads — and the whole cache is discarded at task exit.
    #
    # Put the root *under* `developer.repos_dir` if that is set. uv populates a
    # venv by hardlinking out of its cache, and `link(2)` returns EXDEV across a
    # mount boundary even on one device; a cache on any other mount makes every
    # worktree pay for a full copy instead of sharing one byte set.
    #
    # Ignored, with one warning, when it is relative, missing, unwritable, under
    # a database directory, or at or *above* anything the sandbox already mounts
    # — the cache bind is emitted late, so a destination above an earlier mount
    # would cover it. `executor.resolve_sandbox_cache_dir` owns every one of
    # those rules and never raises.
    sandbox_cache_dir: str = ""
    # Bounding what the key above creates (ISSUE-317, src/istota/maintenance/sandbox_cache_sweeper.py).
    # Moving the caches onto disk is what makes them *persist*, and nothing
    # pruned them: the sweep runs from the scheduler on
    # `scheduler.sandbox_cache_sweep_interval` and gives each per-user cache the
    # package managers' own cheap reclaim (`uv cache prune`, `npm cache verify`),
    # escalating to a full clean only for one still over its ceiling afterwards.
    # A ceiling in bytes rather than an age window, because one
    # large `uv sync` can write 1.8 GB at once and blows any sane
    # window immediately. Inert while `sandbox_cache_dir` is empty.
    sandbox_cache_sweep_enabled: bool = True
    # Per user, in gibibytes. Clamped to a 1 GiB floor by the sweeper: below
    # that the ceiling is under a single dependency resolution's working set, so
    # every sweep would wipe a cache that is doing its job.
    sandbox_cache_max_gb: float = 10.0
    network: NetworkConfig = field(default_factory=NetworkConfig)


@dataclass
class GoogleWorkspaceConfig:
    """Google Workspace CLI integration (OAuth-based)."""
    enabled: bool = False
    client_id: str = ""
    client_secret: str = ""
    scopes: list[str] = field(default_factory=lambda: [
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/calendar.readonly",
        "https://www.googleapis.com/auth/spreadsheets.readonly",
        "https://www.googleapis.com/auth/documents.readonly",
        "https://www.googleapis.com/auth/contacts.readonly",
        "https://www.googleapis.com/auth/contacts.other.readonly",
    ])


@dataclass
class WebFetchConfig:
    """Native-brain daemon-side WebFetch tool ([brain.native.web_fetch]).

    All fields defaulted to safe values, so an absent block enables the tool
    with HTTPS-only, size/time-capped, SSRF-hardened behaviour. Every field but
    ``admin_only`` maps 1:1 onto ``session.tools.WebFetchPolicy``. See
    ``.claude/rules/brain.md``.

    ``admin_only`` is the one that is not a fetch policy, and it is read by
    ``executor.build_allowed_tools`` rather than by the tool: it decides whether
    the tool is registered at all, so it can never reach the object that
    performs a fetch. It is the operator's way back to the posture ISSUE-389
    shipped and ISSUE-449 retired — the tool withheld from a non-admin whatever
    ``enabled`` says, on the grounds that a fetch from the daemon's own network
    namespace is egress the same user's CLI-brain task does not have.

    **Off by default, which is a widening on upgrade and is deliberate.** The
    identity gate was standing in for an egress policy this block already
    carries: ``allow_hosts``, ``block_hosts``, ``extra_blocked_cidrs``,
    ``allowed_ports``, ``allow_http``, the built-in private/reserved IP
    blocklist and ``require_url_provenance`` bound *what* may be reached, and
    they bind every caller identically. An identity gate bounds *who*, and on
    this question that answered the wrong axis: it left an admin's egress
    unbounded by anything the gate did, while a non-admin asking for a web page
    got nothing at all and no reason why. A deployment that wants who-scoping
    back sets this; a deployment that wants the egress narrowed for everybody
    was always meant to set the fields above.
    """

    enabled: bool = True
    admin_only: bool = False
    timeout_seconds: float = 20.0
    max_bytes: int = 5_000_000
    max_content_chars: int = 100_000
    max_redirects: int = 5
    allow_http: bool = False
    allowed_ports: list[int] = field(default_factory=lambda: [80, 443])
    user_agent: str = "IstotaBot/1.0"
    allow_hosts: list[str] = field(default_factory=list)
    block_hosts: list[str] = field(default_factory=list)
    extra_blocked_cidrs: list[str] = field(default_factory=list)
    require_url_provenance: bool = False


@dataclass
class SessionLogConfig:
    """Native-brain session transcripts ([brain.native.session_log]).

    One append-only JSONL file per *task attempt*, holding the run the way it
    happened: the assembled prompt, the system prompt, every assistant turn
    with its thinking and tool calls, every tool result, every compaction,
    every injected steer, and a terminal record. `tasks.execution_trace` keeps
    tool *labels* and no output at all, so a native task that answered wrongly
    could not be reconstructed; this is the artifact that answers "what did the
    model actually see and do".

    Every field is defaulted, so an absent block is the shipping behaviour.
    ``enabled = false`` switches the writer off: it is constructed with no root
    and every method is a no-op. The retention sweep still applies to files
    already on disk until both retention rules are set to zero.

    ``dir`` is the one field that is not used as written. Blank — the default —
    resolves to ``{db_path.parent}/logs`` via
    :func:`istota.session.session_log.resolve_session_log_dir`, which is local
    disk on every shipped shape and behind the sandbox's database mask on two
    of the three. A value set here is taken literally; nothing expands ``~``,
    matching every other path in this file. A *relative* value is honoured and
    then followed against each process's own working directory, so an absolute
    path is what an operator should write; a value naming no directory of its
    own (``/``, ``.``, ``..``) is refused back to the default, because the
    resolved directory is what the retention sweep deletes under.

    **Beyond that refusal the value is trusted**, the way
    ``security.sandbox_cache_dir`` is: the sweep carries no containment rule
    bounding an operator-set root against an ancestor, so it treats every
    subdirectory of whatever is written here as a user's and unlinks the
    ``*.jsonl`` under it. That is settled rather than pending — the reasoning is
    in :func:`istota.session.session_log.sweep_session_logs`, and
    ``config.example.toml`` states it beside the setting so an operator meets it
    before they set one.

    The numbers below are restated from ``session/session_log.py``'s
    ``DEFAULT_*`` constants rather than imported, so ``config.py`` stays below
    the session layer in the import graph — it is loaded by the daemon, the web
    app, the webhook receiver, every CLI invocation and every host-side skill
    CLI the proxy spawns per call. ``tests/test_config_native_session_log.py``
    is what holds the two copies equal.
    """

    enabled: bool = True
    # "" → {db_path.parent}/logs. See resolve_session_log_dir.
    dir: str = ""
    # Age rule, for privacy. 0 keeps everything by age; the ceiling still runs.
    retention_days: int = 14
    # Size ceiling, for the disk, across *every* user. 0 drops the ceiling; the
    # age rule still runs. Clamped to a 0.5 GB floor by the sweep.
    max_total_gb: float = 2.0
    # Per text / thinking block, head-and-tail truncated over the cap. 0 here
    # means NO cap rather than "off" as it does on the two limits above: an
    # uncapped block is one raw tool result at whatever size it came back.
    max_content_chars: int = 32768
    # Per tool-call arguments object, replaced by an honest marker over the
    # cap. 0 = no cap, as above.
    max_args_chars: int = 8192
    # Thinking blocks in the written log. Independent of `tasks transcript`,
    # where thinking stays off by default behind --thinking.
    include_thinking: bool = True


@dataclass
class NativeBrainConfig:
    """Settings for the native harness (``brain.kind = "native"``).

    The native brain runs istota's own agent loop in-process against an
    ``LLMProvider``.

    - ``provider`` — the id of a ``[providers.<id>]`` record (``"anthropic"``,
      ``"openrouter"`` or an operator's own). No default: a native brain with
      no provider is unavailable rather than quietly billing a service (D18).
      The old value ``"openai_compat"`` (a wire protocol) reads as unset.
    - ``providers`` — the providers native may send a request to, opt-in;
      ``provider`` is always one of them. A key held for a provider (the CLI's
      ``anthropic`` key) does not add it.
    - ``model`` — explicit model id (``openai_compat`` does no aliasing).
    - ``base_url`` / ``api_key`` / ``extra_headers``, the wire settings and
      ``model_catalog_*`` — legacy: read for one release through
      ``LEGACY_PROVIDER_SOURCES`` as an implied provider's fields. The
      endpoint and its key belong to ``[providers.<id>]`` now.
    - ``context_window`` — 0 resolves from the live-fetched (OpenRouter) catalog
      or the conservative 200k default; set to override per deployment (the
      documented contract for a non-OpenRouter native endpoint).
    - ``max_turns`` — hard cap on assistant turns per task (loop backstop).
    - ``max_tokens`` — output cap for a model with no ``output_cap`` of its
      own; each request sends at most the model's known limit and a quarter of
      the window (``brain._resolve.effective_output_cap``).
    """

    provider: str = ""  # a [providers.<id>] id; no default (D18)
    # The providers native may send a request to (opt-in): `provider` is always
    # one of them, so empty means `provider` alone. An `anthropic` key held for
    # the CLI does not put `anthropic` here.
    providers: list[str] = field(default_factory=list)
    model: str = ""
    effort: str = ""  # native-brain default effort: low/medium/high/xhigh/max (empty = none)
    base_url: str = ""  # legacy: [providers.<id>] base_url (LEGACY_PROVIDER_SOURCES)
    api_key: str = ""  # legacy: [providers.<id>] api_key / ISTOTA_PROVIDER_<ID>_API_KEY
    extra_headers: dict = field(default_factory=dict)
    context_window: int = 0  # 0 = resolve from fetched catalog / 200k default
    max_turns: int = 100
    max_tokens: int = 32000
    # Per-model capability/window overrides ([brain.native.model_overrides]).
    # Maps a model id to a partial ModelInfo (context_window, supports_thinking,
    # supports_vision, supports_structured_outputs, max_output_tokens, output_cap, prices). Lets a non-Anthropic
    # reasoning/vision model or a small-window local model no live catalog
    # knows declare its real capabilities instead of being degraded to the
    # conservative default (NB-4). Also corrects a single wrong field on a
    # fetched (OpenRouter) model.
    model_overrides: dict = field(default_factory=dict)
    # Compaction sizing. 0 = derive from the model's context window (so a small-
    # window local model compacts sensibly instead of using the Anthropic-sized
    # 16k/20k constants); the derived reserve is never below the output cap.
    # See istota.session.compaction (NB-14).
    compaction_reserve_tokens: int = 0
    compaction_keep_recent_tokens: int = 0
    # Background compaction: start the summary this many tokens below the
    # blocking threshold and place it at a later turn boundary, so the turn
    # does not stall on the summary call. 0 = derive from the window.
    compaction_background: bool = False
    compaction_background_tokens: int = 0
    # cache_control breakpoints. Tri-state: ``None`` takes the provider kind's
    # default (``llm.providers.KIND_DEFAULTS``): on for anthropic, on for
    # openrouter's models that need the marks, off elsewhere. An explicit
    # ``True``/``False`` always wins, for every model.
    prompt_caching: bool | None = None
    # Whether an assistant turn's reasoning is sent back on later turns of the
    # same attempt: "auto" (structured reasoning_details only), "on" (plain
    # reasoning too) or "off". An endpoint that refuses it gets one re-issue
    # without, and replay is off for the rest of the attempt.
    reasoning_replay: str = "auto"
    # Whether requests carry a random per-attempt ``prompt_cache_key`` (cache
    # affinity: OpenRouter routes an attempt's requests to one cache). Tri-state
    # like ``prompt_caching``: ``None`` is on for an openrouter provider and
    # for api.openai.com, off elsewhere.
    prompt_cache_key: bool | None = None
    # How long a cache breakpoint lives: "5m" (the endpoint default) or "1h".
    # A 1h write is priced at twice input when no cost is reported.
    prompt_cache_ttl: str = "5m"
    # Whether tool definitions go out with `"strict": true` (constrained
    # argument sampling): "off", "auto" (when the model's
    # supports_structured_outputs is true) or "on". A refused request gets one
    # re-issue without, and strict is off for the rest of the attempt. "auto"
    # since the round's stage 8 evals: fewer failed edits on the weaker model.
    strict_tool_schemas: str = "auto"
    # Daemon-side WebFetch tool ([brain.native.web_fetch]). Enabled by default
    # with safe caps; native adds it to its tools and the CLI tool harness
    # offers it to a claude_code task.
    web_fetch: WebFetchConfig = field(default_factory=WebFetchConfig)
    # When Bash output exceeds the per-tool cap, spill the full captured output
    # to a temp file under ISTOTA_DEFERRED_DIR and name it in the result so the
    # model can Read it, instead of silently dropping the tail. Default-on;
    # set false to keep the cap-only truncation behaviour.
    bash_spill_full_output: bool = True
    # Turn-budget awareness nudge (ISSUE-187 defect 3). The loop injects an
    # environment notice as the run approaches ``max_turns`` so the model paces
    # itself and delivers a partial answer instead of getting capped mid-plan.
    # Fires once at ``turn_budget_nudge_early_percent`` of the cap (a "~halfway,
    # keep this in mind" reminder), then once each as absolute steps-remaining
    # crosses each value in ``turn_budget_nudge_remaining`` (escalating urgency).
    # The budget is framed as a *shrinking* resource ("~N remaining"), never as
    # an upfront allotment, to avoid anchoring the count as a target. Counted
    # from assistant turns (monotonic across compaction); each threshold fires at
    # most once. Off via ``turn_budget_nudge=false`` for models/deployments that
    # mishandle meta-instructions.
    turn_budget_nudge: bool = True
    turn_budget_nudge_early_percent: int = 50
    turn_budget_nudge_remaining: list[int] = field(default_factory=lambda: [15, 5])
    # Tool-failure nudge: once per attempt, after this many tool calls in a row
    # have failed (an error result, or a Bash command that exited non-zero),
    # the loop tells the model so and steers it off the failing approach.
    # 0 (the default) turns it off: the round's stage 8 evals showed no fewer
    # failed calls with it on, so it ships off until a run shows otherwise.
    tool_failure_nudge_after: int = 0
    # Soft wall-clock deadline (ISSUE-373). The three limits governing a native
    # run — `max_turns`, `scheduler.task_timeout_minutes` and the nudge ladder —
    # are all sized against a brain that answers in a couple of seconds. On a
    # slow fallback the clock arrives first, and the clock is the stop that
    # *discards* the model's work where `max_turns` delivers it under a marker.
    # So the loop stops itself at this percentage of the task timeout, on a
    # stop_reason that preserves the partial answer. The remaining slack is what
    # the hard deadline still covers: a turn that hangs past the soft stop.
    # 0 (or >= 100) turns it off and the hard clock is the only backstop again.
    soft_deadline_percent: int = 90
    # Legacy names for native's provider's `discover` / `discover_ttl_hours`,
    # read for one release through `LEGACY_PROVIDER_SOURCES`. The fetch itself
    # is the scheduler's `model-catalogue` gate (`llm/discovery.py`).
    model_catalog_fetch: bool = True
    model_catalog_cache_ttl_hours: float = 24.0
    # Per-attempt JSONL transcript of the run ([brain.native.session_log]).
    # Native-only: the other two brains already get one from the `claude` CLI.
    session_log: SessionLogConfig = field(default_factory=SessionLogConfig)


class LoaderMap(Mapping):
    """A read-only mapping the loader builds onto a config: no TOML table, and
    shared rather than duplicated by `copy.deepcopy` (it holds key wrappers
    that refuse to be pickled)."""

    __slots__ = ("_data",)

    def __init__(self, data: Mapping | None = None) -> None:
        self._data = dict(data or {})

    def __getitem__(self, key):
        return self._data[key]

    def __iter__(self) -> Iterator:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return f"LoaderMap({sorted(self._data)!r})"

    def __copy__(self) -> "LoaderMap":
        return self

    def __deepcopy__(self, memo) -> "LoaderMap":
        return self


@dataclass
class ClaudeCodeBrainConfig:
    """Settings for the headless ``claude -p`` brain (``brain.kind =
    "claude_code"``, the default).

    ``model`` and ``effort`` are **this brain's** defaults, applied when nothing
    pins one for the task. They used to be the top-level ``model`` / ``effort``,
    a vestige of there having been one brain: sitting at the root they read as a
    deployment-wide default, and the executor treated them as one, filling every
    request with them whatever brain was about to run. That shadowed the other
    brains' own configured defaults, so a room pinned to ``native`` with
    ``[brain.native] model`` set ran the *Claude Code* model against the native
    endpoint — billed per token, and a hard failure rather than a wrong bill
    anywhere the endpoint does not happen to serve Anthropic ids (ISSUE-418).
    The top-level keys still load and are migrated onto this block by
    ``_apply_legacy_brain_defaults``, with a warning; they
    are not read anywhere else. Per-brain rather than deployment-wide is what
    ``[brain.native]`` already did, and the ``or`` chain in each brain is now
    the single place a default is applied.

    Beyond those two the block is the **subscription usage poll**. On a
    subscription deployment the dashboard's cost column is deliberately blank (a
    plan-equivalent list price is not spend), so the real budget is the
    rate-limit windows Anthropic reports at ``GET /api/oauth/usage``.
    ``istota.usage.subscription`` fetches them; the doctor check, the ``/admin``
    card and ``!usage`` render them.

    Every field is defaulted, so an absent ``[brain.claude_code]`` block is the
    shipping behaviour. The poll is read-only: the credential is never written
    and never refreshed. ``subscription_usage = false`` makes the doctor check
    ``SKIP`` and the admin card **absent** — the section key is omitted rather
    than carrying ``available: false`` with a reason. The reason existed while a
    missing reading meant something was wrong; it stopped being right once the
    endpoint turned out to answer the long-lived setup token both server shapes
    deploy with a persistent 429, which made the note permanent and left it
    naming nothing an operator could do.

    ``_validate_claude_code_brain`` (config load) corrects a configuration that
    would make the feature misbehave — see its docstring for the three rules.
    """

    # This brain's own default model / effort, used when the task pins none.
    # Accepts everything `model` has always accepted: a canonical id, a
    # shortcut, a role tier, any of them plus a `:effort` modifier. Resolved
    # through this brain's alias table at the point of use, not here.
    model: str = ""
    effort: str = ""  # low/medium/high/xhigh/max (empty = the model's own default)
    # How the `claude` CLI authenticates:
    # "subscription" (the OAuth token, never an API key) or "api_key" (the
    # `anthropic` provider's key, never the token). Empty derives it once per
    # process from the environment (`llm.providers.resolve_cli_auth`).
    auth: str = ""
    # The advisor model (the claude CLI's `--advisor`):
    # an ID or alias resolved like `model`, carrying no effort. Empty = none.
    # Dropped whenever a task pins its own model (`executor._resolve_advisor`).
    # It must be a model able to act as an advisor; Istota does not check that.
    # Read at the root as `advisor_model` until it moved here.
    advisor_model: str = ""
    # What the CLI may reach besides its model endpoint, each "host" (443) or
    # "host:port" (`sandbox.cli_proxy`).
    extra_hosts: list[str] = field(default_factory=list)
    # Filled by the loader from `[security]`: whether "sandbox" and "network" are on,
    # which decides the CLI's network namespace (`sandbox.cli_proxy.namespace_wanted`).
    # A brain is given this block alone.
    boundary: Mapping = field(default_factory=LoaderMap, repr=False, compare=False)
    # Poll api.anthropic.com for plan utilization at all.
    subscription_usage: bool = True
    # One deployment-wide fetch per this window; every surface reads the same
    # disk cache, so the dashboard's 60s auto-refresh costs nothing.
    subscription_usage_cache_ttl_seconds: int = 1800
    # Matches doctor.PROBE_TIMEOUT.
    subscription_usage_timeout_seconds: float = 10.0
    # Doctor WARNs and the tile turns amber at or above warn; the tile turns red
    # at or above high. Never a FAIL at any utilization — a busy plan is a fact
    # about the plan, not a defect in the host.
    subscription_usage_warn_percent: float = 80.0
    subscription_usage_high_percent: float = 95.0
    # A stale-cache reading older than this is reported as SKIP rather than as
    # a current one: a reading this old means the fetches are failing, which on
    # a server shape is the steady state rather than a fault, so there is
    # nothing to check. Reporting it as WARN named nothing actionable.
    subscription_usage_stale_after_seconds: int = 3600


@dataclass
class BrainConfig:
    """Selects which brain implementation handles model invocation.

    ``"claude_code"`` (default) wraps the ``claude`` CLI subprocess.
    ``"native"`` runs istota's own agent loop in-process; its settings live in
    the nested ``native`` block (``[brain.native]`` in TOML).
    ``[brain.claude_code]`` holds the
    subscription usage poll, which is read regardless of ``kind`` — a native
    primary with a ``claude_code`` fallback burns the same plan.

    ``source_type_overrides`` maps a task ``source_type`` (``scheduled``,
    ``heartbeat``, ``talk``, …) to a brain kind, overriding ``kind`` for
    matching tasks. This is the gradual-rollout knob: move cron/heartbeat to
    the native brain while interactive tasks stay on ``claude_code``. Set in
    TOML as ``[brain.source_type_overrides]``.

    ``room_selectable`` names the brain kinds a room may pin for itself. Empty
    (the default) means no room may override the brain, so the feature ships
    inert and an operator opts in by naming kinds. It is a gate rather than a
    preference: a brain kind selects an isolation posture, and a change to an
    enforcement mechanism should not arrive switched on by an upgrade. Set in
    TOML as ``[brain] room_selectable``.
    """
    kind: str = "claude_code"
    native: NativeBrainConfig = field(default_factory=NativeBrainConfig)
    claude_code: ClaudeCodeBrainConfig = field(default_factory=ClaudeCodeBrainConfig)
    source_type_overrides: dict[str, str] = field(default_factory=dict)
    room_selectable: list[str] = field(default_factory=list)
    # Add config/system-prompt.md to every brain's system prompt: the claude CLI
    # brains take it in place of Claude Code's default, the native brain appends
    # it to its own. Read at the root until it moved here.
    custom_system_prompt: bool = False
    # Availability failover (brain-fallback spec). When the primary brain is
    # unavailable (usage limit / not_found), the task runs
    # on ``fallback`` with that brain's own configured settings. "" = no
    # fallback, for every brain kind — no implicit target (ISSUE-362; see
    # brain._fallback.effective_fallback_kind).
    fallback: str = ""
    # Include a persistent transient_api_error in the reroute trigger set.
    # On by default (ISSUE-212): a capacity signal that survived the primary's
    # own in-brain retries is exactly what the fallback exists to absorb, and
    # the alternative is handing the user a raw provider error. Not a hair
    # trigger — the primary has already burned API_RETRY_MAX_ATTEMPTS by then.
    fallback_on_transient: bool = True
    # Availability-breaker cooldown: once the primary reports a persistent
    # unavailability, subsequent tasks skip it for this long. 0 disables
    # stickiness (every task probes the primary first).
    fallback_cooldown_seconds: int = 900
    # Set by the loader, never from the file. The resolved providers
    # (`llm.providers.build_providers`), so `make_brain` can hand the native
    # brain its provider without a `Config`; and the brain kinds that are not
    # configured, kind -> reason (`brain_unconfigured_reason`). Fields rather
    # than attributes so `dataclasses.replace` (every routed config) keeps them;
    # read-only mappings, not dicts, since they are no TOML table.
    provider_specs: Mapping = field(default_factory=LoaderMap, repr=False, compare=False)
    unconfigured: Mapping = field(default_factory=LoaderMap, repr=False, compare=False)


@dataclass
class BriefingsModuleConfig:
    """Module-level config for the first-class briefings module (``[briefings]``).

    Governs the module's per-user content store + archive.

    ``archive_retention_days`` — prune archived briefings older than this per
    insert (0 = keep forever). ``default_lookback_hours`` seeds the email/rss
    source lookback window when a source omits it. ``max_source_chars`` caps a
    single source's gathered text — for the list-shaped ``todos`` source it is
    spent item by item and an item is never split, since a cut mid-line would
    render as a todo the file never contained.

    ``max_browse_chars`` is the same cap for a ``browse`` source, which is
    separate because that source gathers *markdown* rather than flattened
    text: the URLs it keeps (the whole point of ISSUE-192) cost characters,
    and a frontpage spends its first couple of thousand on masthead chrome
    before the headline grid starts, so the text budget would cut above the
    content. Both are per-source caps an operator can lower; a source's own
    ``max_chars`` still wins over either.
    """
    archive_retention_days: int = 90
    default_lookback_hours: int = 12
    max_source_chars: int = 5000
    max_browse_chars: int = 20000
    # Inline `[anchor](url)` links preserved per newsletter body. Newsletters are
    # link soup (unsubscribe / social / tracking chrome), so the converter
    # filters hard and this caps what survives the filter — an over-cap anchor
    # keeps its text and loses only the destination. 0 = unlimited.
    newsletter_max_links_per_source: int = 20
    # Timezone shared briefing blocks evaluate their cron in. Shared blocks are
    # global (generated once, no per-user timezone) so this is a single
    # operator-chosen zone — typically the operator's local zone so the
    # morning/evening regeneration windows line up with their day. Defaults to
    # "UTC" (the historical behaviour). Invalid names fall back to UTC at run
    # time (see scheduler.check_shared_blocks). Set via
    # ``[briefings] shared_block_timezone`` (Ansible ``istota_briefing_shared_tz``).
    shared_block_timezone: str = "UTC"
    # Module-owned shared blocks (``[[briefings.shared_blocks]]``), generated
    # once globally into ``shared_kv`` and read by user briefings through a
    # ``shared_block`` source. Parsed by hand: ``load_config`` seeds
    # ``DEFAULT_SHARED_BLOCKS`` when the config declares none, and an explicit
    # empty list opts out. A directly-constructed Config has none. Read at the
    # root as ``[[briefing_shared_blocks]]`` until it moved here.
    shared_blocks: list[BriefingSharedBlock] = field(default_factory=list)


@dataclass
class HealthModuleConfig:
    """Module-level config for the health module (``[health]``).

    ``max_document_bytes`` caps a single stored document (scan, discharge
    summary, vaccination card) and every upload the health routes read
    (lab reports, imports, labs CSVs). ``0`` means unlimited — the documented
    escape hatch for a user whose scanner produces genuinely large files.
    """
    max_document_bytes: int = 25 * 1024 * 1024


@dataclass
class HeartbeatConfig:
    """HEARTBEAT.md's daemon-side checks (``[private_hosts]`` only, no section).

    ``private_hosts`` is set by the loader from ``[private_hosts]``: the only
    names, exact ones, a ``url-health`` check may fetch, public or private. Unlike every
    other consumer a grant is needed for a public host too, because a task can
    write the file and a GET carries data in its name, path and query.
    """
    private_hosts: list[str] = field(default_factory=list)


@dataclass
class EgressConfig:
    """A job's or assignment's network grants (``[private_hosts]`` only, no section).

    ``private_hosts`` is set by the loader from ``[private_hosts]``: the exact names an
    owner's grant may name at any port, and may reach on a private address. The
    grant is still per job: this alone opens nothing to any task.
    """
    private_hosts: list[str] = field(default_factory=list)


@dataclass
class NtfyConfig:
    """The servers ntfy pushes go to (``[private_hosts]`` only, no section).

    ``private_hosts`` is set by the loader from ``[private_hosts]``: the names
    a user's ntfy server may have on a private address. Everything else about
    ntfy is per user, in the ``secrets`` table.
    """
    private_hosts: list[str] = field(default_factory=list)


@dataclass
class BookmarksConfig:
    """The `bookmarks` skill's servers (``[private_hosts]`` only, no section).

    ``private_hosts`` is set by the loader from ``[private_hosts]``: the names
    a user's Karakeep may have on a private address.
    """
    private_hosts: list[str] = field(default_factory=list)


@dataclass
class FeedsModuleConfig:
    """Module-level config for the feeds module (``[feeds]``).

    ``private_hosts`` is set by the loader from ``[private_hosts]``: the names
    an RSS or Atom feed may reach on a private address. Unlike ``[sharing]``,
    plain http to a public host is allowed: the user chose the scheme, and the
    request carries nothing the daemon adds.
    """
    private_hosts: list[str] = field(default_factory=list)


@dataclass
class MoneyModuleConfig:
    """Module-level config for the money module (``[money]``).

    ``autoclass_lookup`` gates the portfolio module's ticker-metadata lookup,
    which sends every newly imported symbol to a third-party quote API. Held
    symbols are private financial data and the call runs in the unsandboxed
    daemon/web process — outside the CONNECT allowlist, so
    ``[security.network]`` cannot restrain it. Default on (the classification
    it buys is the feature); off keeps the offline description heuristics,
    which need no network at all.

    ``classifier`` turns on the model pass over imported transactions that no
    user rule classified (``money/classify_requests.py``). It sends each such
    transaction's merchant description, amount, date, source category and
    import-account label, with the user's category and tag names and up to 30
    of their earlier classified descriptions as examples, to the model
    provider the deployment already uses for chat. No account numbers and no
    ledger account names are sent. Off, imports are classified by rules alone
    and nothing is sent. ``classifier_model`` is a role alias or model id,
    ``classifier_timeout_seconds`` bounds one call, and
    ``classifier_max_rows`` bounds one run; rows past it wait for the next.

    ``statement_conversion`` lets the model convert an uploaded statement that
    no parser and no saved layout reads (``money/convert_requests.py``). For a
    delimited file it sends the first 20 lines and up to 30 sampled rows, each
    cell cut to 80 characters, so header names, dates, descriptions, amounts
    and any account number the file prints go to the model provider the
    deployment already uses for chat; the model answers with a layout and code
    reads every row. For a PDF statement it sends the text of every page, up
    to ``statement_max_pages``, in chunks of a few pages, so every description,
    amount, balance and any account number printed on the statement goes to
    that provider; the model answers with the rows and code keeps only those
    whose amounts are printed on their page. Off, only standard CSV, OFX and
    files with a saved layout convert, and nothing is sent. ``statement_model`` is a role alias or model
    id, ``statement_timeout_seconds`` bounds one call, and
    ``statement_max_pages`` is the longest PDF statement accepted.

    ``fx_sources`` names the exchange-rate sources the daily money job fetches
    from, ``ECB`` (www.ecb.europa.eu) and ``NBP`` (api.nbp.pl), host-side
    and outside the CONNECT allowlist, as the Monarch sync is. An NBP
    request names only a currency and a date range, an ECB one nothing. With
    both named, ledgers holding a currency other than their own take the
    ECB's rates, or NBP's where one converts into zloty or holds a currency
    only NBP publishes; ``PL`` entities always take NBP's. Empty turns every
    request off, issuing an invoice included: without ``NBP`` a ``PL``
    entity's foreign-currency invoice needs its rate stored already.
    """
    autoclass_lookup: bool = True
    classifier: bool = True
    classifier_model: str = "classifier"
    classifier_timeout_seconds: float = 60.0
    classifier_max_rows: int = 400
    statement_conversion: bool = True
    statement_model: str = "general"
    statement_timeout_seconds: float = 120.0
    statement_max_pages: int = 30
    fx_sources: list[str] = field(default_factory=lambda: ["ECB", "NBP"])


@dataclass
class ProviderConfig:
    """One ``[providers.<id>]`` table: an endpoint and the key for it.

    ``kind`` is ``anthropic``, ``openrouter`` or ``openai_compat`` and decides
    the model source, the wire defaults and the path rule (see
    ``llm.providers``). The five wire settings are ``None`` when unset, which
    takes the kind's default; ``compat`` holds the rest of what an endpoint
    accepts (``cost_accounting``, ``attribution_headers``,
    ``max_completion_tokens``, ``reasoning_effort``). ``models`` declares models
    no list carries, each a table with at least ``id``. ``default_model`` is the
    id a native room or job on this provider runs when it pins none (D22);
    for native's default provider ``[brain.native] model`` wins.

    The key is ``api_key`` here, overridden by
    ``provider_key_variable(id)``; headers by ``provider_headers_variable(id)``.
    """

    kind: str = ""
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    extra_headers: dict = field(default_factory=dict, repr=False)
    prompt_caching: bool | None = None
    prompt_cache_key: bool | None = None
    prompt_cache_ttl: str | None = None
    strict_tool_schemas: str | None = None
    reasoning_replay: str | None = None
    compat: dict = field(default_factory=dict)
    discover: bool = True
    discover_ttl_hours: float = 24.0
    models: list[dict] = field(default_factory=list)
    default_model: str = ""


def builtin_provider_configs() -> dict[str, "ProviderConfig"]:
    """The built-in providers, present without a table."""
    return {
        provider_id: ProviderConfig(kind=kind, base_url=base_url)
        for provider_id, (kind, base_url) in BUILTIN_PROVIDERS.items()
    }


@dataclass
class ModelsConfig:
    """Operator-controlled model alias registry (``[models.aliases]``).

    One operator-visible table covering **both** the portable tiers
    (``fast``/``general``/``smart``) and the provider shortcuts
    (``opus``/``sonnet``/``haiku``). The shipped default set lives on the active
    brain in ``brain.claude_code.DEFAULT_ALIASES`` as the overridable floor;
    operators overlay any name here.

    Each alias value is the **raw parsed structure** — either a bare string
    (legacy flat, namespace-agnostic) or a per-namespace table
    (``{anthropic: "opus", openai_compat: {model = "...", effort = "high"}}``)
    so one definition covers every brain family. A reserved ``portable = true``
    key inside a table marks a custom alias as a cross-brain intent.
    Normalization into ``RoleTarget`` objects happens once in
    ``brain._roles.set_alias_overrides``; this field carries the raw shape so the
    namespace-aware validation loop can inspect it. Effort is an orthogonal
    ``:effort`` modifier on any reference, never baked into an alias name.
    """

    aliases: dict[str, str | dict] = field(default_factory=dict)
    # `[models.overrides."<ref>"]`: per-field patches over the catalogue, keyed
    # by `provider/id`. One naming a model no layer has is ignored.
    overrides: dict[str, dict] = field(default_factory=dict)
    # The file holding the key used only to list Anthropic's models (`GET
    # /v1/models`). A path, never the key: the discovery fetch reads the file
    # each time and nothing else does, so no `Config` holds the value.
    # Empty is the stack's secret file, `DEFAULT_ANTHROPIC_LISTING_KEY_FILE`.
    anthropic_listing_key_file: str = ""
    # `[models] enabled`: glob patterns over `provider/id` refs naming what a
    # non-admin may pick (an admin picks from the whole catalogue). `None` is
    # unset, which is `brain._resolve.default_enabled_patterns`; `[]` is a
    # deliberate "aliases only".
    enabled: list[str] | None = None


#: Where compose mounts the model-listing key on the daemon.
DEFAULT_ANTHROPIC_LISTING_KEY_FILE = "/run/secrets/istota_anthropic_listing_key"


def anthropic_listing_key_path(config: "Config") -> Path:
    """The file the Anthropic model-list fetch reads its key from."""
    return Path(config.models.anthropic_listing_key_file or DEFAULT_ANTHROPIC_LISTING_KEY_FILE)


@dataclass
class ExperimentalConfig:
    """Operator-scoped feature flags. See ``src/istota/experimental.py``."""

    features: list[str] = field(default_factory=list)

    def is_enabled(self, feature: str) -> bool:
        return feature in self.features


@dataclass
class PushConfig:
    """Deployment APNs credential and push dispatch cadence."""

    enabled: bool = False
    apns_key_path: str = ""
    apns_key_id: str = ""
    apns_team_id: str = ""
    apns_topic: str = "com.cynium.istota"
    dispatch_interval_seconds: int = 5
    chat_delay_seconds: int = 15
    max_age_seconds: int = 300
    alert_batch_limit: int = 200
    # `legacy` sends today's plaintext payloads; `private` seals previews for
    # enrolled devices and sends every other device a fixed generic alert.
    content: str = "legacy"
    # Ed25519 PKCS8 PEM; its public half is the sibling `<path>.pub`.
    signing_key_path: str = ""
    # `relay` sends through `relay_url` with each device's send capability and
    # no APNs key here; it requires `content = "private"`.
    delivery: str = "direct"
    # A base URL that may carry a path; normalized once at load.
    relay_url: str = ""
    relay_timeout_seconds: int = 15
    # Where each relay device's send capability is written (`<device id>.cap`);
    # empty means `push/relay` beside the framework database.
    push_credentials_dir: str = ""

    @property
    def dispatching(self) -> bool:
        """Whether the dispatcher sends at all; discovery offers push only then."""
        return self.enabled and self.dispatch_interval_seconds > 0


PUSH_CONTENT_MODES = ("legacy", "private")
PUSH_DELIVERY_MODES = ("direct", "relay")
RELAY_URL_MAX_LENGTH = 256


def normalize_relay_url(raw: str) -> str:
    """The one form of a relay base URL, or ``ValueError`` naming what is wrong.

    Scheme and host lowercased, the default port and a trailing slash dropped,
    the path kept as written since it is the relay's prefix for this app. The
    app compares this form, path included, with its compiled-in relay URL, and
    endpoints are appended to it, so anything that could make two spellings
    reach different places is refused rather than cleaned up.
    """
    value = raw.strip()
    if not value:
        raise ValueError("it is empty")
    if len(value) > RELAY_URL_MAX_LENGTH:
        raise ValueError(f"it is longer than {RELAY_URL_MAX_LENGTH} characters")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in value):
        raise ValueError("it contains whitespace, a control character or a backslash")
    if "?" in value or "#" in value:
        raise ValueError("it has a query or a fragment")
    parts = urlsplit(value)
    if parts.scheme.lower() != "https":
        raise ValueError("it is not https://")
    if "@" in parts.netloc:
        raise ValueError("it carries userinfo")
    host = parts.hostname or ""
    if not host:
        raise ValueError("it has no host")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("its port is not a number") from None
    if port == 0:
        raise ValueError("its port is 0")
    path = parts.path
    lowered = path.lower()
    if ".." in path or "//" in path or "%2f" in lowered or "%2e" in lowered:
        raise ValueError("its path contains '..', '//', '%2f' or '%2e'")
    if ":" in host:
        host = f"[{host}]"
    authority = host if port in (None, 443) else f"{host}:{port}"
    return f"https://{authority}{path.rstrip('/')}"


def _validate_push_delivery(push: PushConfig) -> None:
    """Raise on a `[push] delivery` that could forward plaintext or reach the wrong relay.

    Normalizes ``relay_url`` in place, so the form checked here is the only one
    any later reader sees. Runs after ``_validate_push_content``, so a relay
    without a signing key has already been refused there.
    """
    if push.delivery not in PUSH_DELIVERY_MODES:
        raise ValueError(
            f"[push] delivery={push.delivery!r} is not valid. "
            f"Use one of: {', '.join(PUSH_DELIVERY_MODES)}."
        )
    if push.delivery != "relay":
        return
    if push.content != "private":
        raise ValueError(
            '[push] delivery = "relay" needs content = "private": the relay '
            "forwards only encrypted envelopes, never plaintext previews."
        )
    try:
        push.relay_url = normalize_relay_url(push.relay_url)
    except ValueError as exc:
        raise ValueError(
            f'[push] delivery = "relay" needs relay_url (or ISTOTA_PUSH_RELAY_URL) '
            f"to be an https:// base URL with no userinfo, query or fragment: {exc}."
        ) from None
    if push.relay_timeout_seconds < 1:
        raise ValueError("[push] relay_timeout_seconds must be at least 1.")


def _validate_push_content(push: PushConfig) -> None:
    """Raise on a `[push] content` the dispatcher could not honour.

    A hard failure, like ``outbound_approval_floor``: falling back to
    ``legacy`` would send plaintext previews an operator asked to keep private.
    """
    if push.content not in PUSH_CONTENT_MODES:
        raise ValueError(
            f"[push] content={push.content!r} is not valid. "
            f"Use one of: {', '.join(PUSH_CONTENT_MODES)}."
        )
    if push.content == "private" and not push.signing_key_path.strip():
        raise ValueError(
            '[push] content = "private" needs signing_key_path (or '
            "ISTOTA_PUSH_SIGNING_KEY_PATH); run `istota push keygen` (`istota-stack push-key create` "
            "on the stack) to create the key."
        )


@dataclass
class Config:
    bot_name: str = "Istota"  # User-facing name (used in chat, emails, folder names)
    emissaries_enabled: bool = True  # Include config/emissaries.md in system prompt
    worldview_enabled: bool = True  # Include config/worldview.md in system prompt, between emissaries and persona (#929)
    # DEPRECATED (ISSUE-418): these were the *claude_code* brain's defaults
    # living at the root, where they read as deployment-wide and were applied to
    # every brain — shadowing each other brain's own configured default. They
    # are migrated onto `[brain.claude_code]` by
    # `_apply_legacy_brain_defaults` and are read nowhere else. Kept as fields
    # because every existing deployment sets them; a rollback has to load a
    # config written by the newer version and vice versa.
    model: str = ""  # deprecated alias for [brain.claude_code] model
    effort: str = ""  # deprecated alias for [brain.claude_code] effort
    max_memory_chars: int = 0  # cap total memory in prompts (0 = unlimited)
    max_knowledge_facts: int = 50  # facts per prompt; core ones never cut, half kept for matches (0 = unlimited)
    db_path: Path = field(default_factory=lambda: Path("data/istota.db"))
    nextcloud: NextcloudConfig = field(default_factory=NextcloudConfig)
    talk: TalkConfig = field(default_factory=TalkConfig)
    email: EmailConfig = field(default_factory=EmailConfig)
    sms: SmsConfig = field(default_factory=SmsConfig)
    whatsapp: WhatsAppConfig = field(default_factory=WhatsAppConfig)
    conversation: ConversationConfig = field(default_factory=ConversationConfig)
    speech_gate: SpeechGateConfig = field(default_factory=SpeechGateConfig)
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    vpn: VpnConfig = field(default_factory=VpnConfig)
    transcription: TranscriptionConfig = field(default_factory=TranscriptionConfig)
    devbox: DevboxConfig = field(default_factory=DevboxConfig)
    wordpress: WordPressConfig = field(default_factory=WordPressConfig)
    mail_accounts: MailAccountsConfig = field(default_factory=MailAccountsConfig)
    sharing: SharingConfig = field(default_factory=SharingConfig)
    secret_links: SecretLinksConfig = field(default_factory=SecretLinksConfig)
    relics: RelicsConfig = field(default_factory=RelicsConfig)
    i18n: I18nConfig = field(default_factory=I18nConfig)
    servarr: ServarrConfig = field(default_factory=ServarrConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    briefings: BriefingsModuleConfig = field(default_factory=BriefingsModuleConfig)
    health: HealthModuleConfig = field(default_factory=HealthModuleConfig)
    feeds: FeedsModuleConfig = field(default_factory=FeedsModuleConfig)
    heartbeat: HeartbeatConfig = field(default_factory=HeartbeatConfig)
    egress: EgressConfig = field(default_factory=EgressConfig)
    ntfy: NtfyConfig = field(default_factory=NtfyConfig)
    bookmarks: BookmarksConfig = field(default_factory=BookmarksConfig)
    money: MoneyModuleConfig = field(default_factory=MoneyModuleConfig)
    brain: BrainConfig = field(default_factory=BrainConfig)
    memory_search: MemorySearchConfig = field(default_factory=MemorySearchConfig)
    playbooks: PlaybooksConfig = field(default_factory=PlaybooksConfig)
    assignments: AssignmentsConfig = field(default_factory=AssignmentsConfig)
    traffic: TrafficConfig = field(default_factory=TrafficConfig)
    sleep_cycle: SleepCycleConfig = field(default_factory=SleepCycleConfig)
    channel_sleep_cycle: ChannelSleepCycleConfig = field(default_factory=ChannelSleepCycleConfig)
    developer: DeveloperConfig = field(default_factory=DeveloperConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    site: SiteConfig = field(default_factory=SiteConfig)
    caldav: CaldavConfig = field(default_factory=CaldavConfig)
    location: LocationReceiverConfig = field(default_factory=LocationReceiverConfig)
    google_workspace: GoogleWorkspaceConfig = field(default_factory=GoogleWorkspaceConfig)
    web: WebConfig = field(default_factory=WebConfig)
    push: PushConfig = field(default_factory=PushConfig)
    models: ModelsConfig = field(default_factory=ModelsConfig)
    providers: dict[str, ProviderConfig] = field(default_factory=builtin_provider_configs)
    # Host -> the consumers it is granted to; each consumer's field is set from it.
    private_hosts: dict[str, list[str]] = field(default_factory=dict)
    experimental: ExperimentalConfig = field(default_factory=ExperimentalConfig)
    users: dict[str, UserConfig] = field(default_factory=dict)  # nc_username -> UserConfig
    # Legacy migration declarations. Never copied into new personal schedules.
    default_briefings: list[BriefingConfig] = field(default_factory=list)
    admin_users: set[str] = field(default_factory=set)  # users with full system access
    workspace_path: Path | None = None  # On-disk root of the bot's file tree
    # The mount the workspace lives on, when it is one: checked for liveness by
    # doctor and the backup guard. Read under its old name, nextcloud_mount_path.
    workspace_mount_path: Path | None = None
    skills_dir: Path = field(default_factory=lambda: Path("config/skills"))
    bundled_skills_dir: Path | None = None  # Override bundled skills dir (for testing)
    disabled_skills: list[str] = field(default_factory=list)  # instance-wide skills to exclude
    temp_dir: Path = field(default_factory=lambda: Path("/tmp/istota"))
    # Local-disk root for per-user module SQLite DBs (feeds/health/location/money).
    # These live OFF the Nextcloud mount so they can use WAL safely — WAL's
    # mmap'd -shm SIGBUSes on the rclone FUSE mount (ISSUE-157). User-facing
    # workspace files (health uploads, money ledgers, feeds exports) stay on the
    # mount; only the .db relocates here. None (default) derives
    # ``{db_path.parent}/modules`` — i.e. alongside the framework DB, which is
    # already local. Set explicitly to override (guarded against the mount).
    module_data_dir: Path | None = None
    config_path: Path | None = None  # Set by load_config() to the file actually loaded
    # `profile_generation.generation` as of the last `user_profiles` overlay
    # applied to `users`, and when this process last asked. Process state for
    # `refresh_user_profiles_if_changed`, not settings.
    _profile_generation: int = field(default=-1, repr=False, compare=False)
    _profile_checked_at: float = field(default=0.0, repr=False, compare=False)
    _profile_refresh_failing: bool = field(default=False, repr=False, compare=False)
    _profile_user_ids: set[str] = field(default_factory=set, repr=False, compare=False)
    # The `claude` CLI's auth mode, resolved once per process that builds a CLI
    # env (`llm.providers.resolve_process_auth`), never by `load_config`.
    _cli_mode: str | None = field(default=None, repr=False, compare=False)
    _cli_mode_resolved: bool = field(default=False, repr=False, compare=False)
    _configured_user_ids: set[str] | None = field(default=None, repr=False, compare=False)
    _user_registry_complete: bool = field(default=True, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.workspace_path is None:
            self.workspace_path = self.workspace_mount_path

    @property
    def bot_dir_name(self) -> str:
        """Lowercase bot name used for Nextcloud folder names.

        Spaces replaced with underscores, non-ASCII/non-alphanumeric chars stripped.
        e.g. "Mister Jones" -> "mister_jones", "My-Bot 2" -> "my-bot_2"
        """
        import re
        name = self.bot_name.lower().strip()
        name = re.sub(r'\s+', '_', name)
        name = re.sub(r'[^a-z0-9_\-]', '', name)
        return name or "istota"

    @property
    def has_workspace(self) -> bool:
        """Whether a local workspace tree is configured."""
        return self.workspace_path is not None

    @property
    def nextcloud_enabled(self) -> bool:
        """Whether a Nextcloud server is configured: Talk, the ``nextcloud``
        skill, OCS, avatars and DAV calls are possible.

        Says nothing about where the workspace lives; that is
        :attr:`storage_is_nextcloud`.
        """
        return bool(self.nextcloud.url)

    @property
    def storage_is_nextcloud(self) -> bool:
        """Whether the workspace *is* the bot's Nextcloud files, through the mount.

        A URL and ``workspace_mount_path`` both set. A URL alone is a Nextcloud
        install with a local workspace, which is described as a workspace, not
        as Nextcloud. Selects storage vocabulary and every path that only makes
        sense when the files are in Nextcloud.
        """
        return self.nextcloud_enabled and self.workspace_mount_path is not None

    @property
    def storage_backend(self) -> str:
        """Canonical storage backend label: ``"nextcloud"`` | ``"local"``.

        Single source of truth for prompt/skill storage vocabulary.
        """
        return "nextcloud" if self.storage_is_nextcloud else "local"

    @property
    def storage_label(self) -> str:
        """Short noun for prose. ``"Nextcloud"`` when Nextcloud-backed, else
        ``"your workspace"`` (a mid-sentence noun phrase, not a proper noun)."""
        return "Nextcloud" if self.storage_is_nextcloud else "your workspace"

    def workspace_root(self, user_id: str | None = None) -> Path | None:
        """Root of the local workspace tree (``None`` when none exists).

        Scoped to the user's ``/Users/{user_id}`` subtree when ``user_id`` is
        given, else the bare workspace root. A de-duplication of the
        ``workspace / "Users" / uid`` idiom inlined across the codebase — not a
        storage abstraction (no backend switch).

        **Scoped through :func:`~istota.sandbox.user_scope.scoped_user_dir`, not
        joined.** The join is not the check it reads as: ``.`` is discarded,
        an absolute component replaces the root and ``..`` is a child by name
        and the parent on disk, so ``{workspace}/Users`` — every user's directory
        at once — was one bad ``user_id`` away (ISSUE-402). That matters here
        rather than only cosmetically because this is the root
        ``outbound_drafts._confined_attachment`` confines a held draft's
        attachments to and the root ``scheduler_deferred`` scopes a deferred
        health op's source path against, both of them in the unsandboxed
        daemon. ``None`` for a ``user_id`` that does not name a plain child,
        which every caller already handles as "no local workspace" — refusing
        rather than falling back, since the fallback is the exposure.
        """
        if self.workspace_path is None:
            return None
        root = self.workspace_path
        if not user_id:
            return root
        return scoped_user_dir(root / "Users", user_id)

    def module_db_root(self) -> Path:
        """Local-disk root holding every user's per-module SQLite DBs.

        When ``module_data_dir`` is unset (None) the root derives as
        ``{db_path.parent}/modules`` — alongside the framework DB, which is
        already local, so it needs no guard. An *explicitly* configured
        ``module_data_dir`` is refused if it resolves under a configured
        ``workspace_mount_path``. That field names a real mountpoint (an rclone
        FUSE mount, or a host folder shared into a VM), and a WAL DB on the rclone
        mount would SIGBUS the process, so a misconfigured value fails loud
        rather than at runtime.

        Split out of ``module_db_path`` because the sandbox needs the root on
        its own: ``build_bwrap_cmd`` masks it, and ``_validate_workspace_dir``
        refuses a REPL workspace that would bind it back in. Deriving that root
        in three places is how it went unmasked in the first place.
        """
        if self.module_data_dir is None:
            return Path(self.db_path).parent.resolve() / "modules"
        root = Path(self.module_data_dir).resolve()
        mount = self.workspace_mount_path
        if mount is not None and root.is_relative_to(Path(mount).resolve()):
            raise ValueError(
                f"module_data_dir {root} is under workspace_mount_path "
                f"{mount}; per-module DBs must live on local disk (WAL -shm "
                "SIGBUSes on the rclone FUSE mount — ISSUE-157)"
            )
        return root

    def module_db_path(self, user_id: str, module: str) -> Path:
        """Local-disk path for a user's per-module SQLite DB.

        ``{module_db_root()}/{user_id}/{module}.db``. Module DBs live on local
        disk (not the Nextcloud mount) so they can use WAL — WAL's mmap'd -shm
        SIGBUSes on the rclone FUSE mount (ISSUE-157). The module loaders pass
        the result as the ``db_path`` override into their workspace synth, so
        the user-facing ``data_dir`` (health uploads, money ledgers, feeds
        exports) stays on the mount while only the ``.db`` relocates.
        """
        return self.module_db_root() / user_id / f"{module}.db"

    def resolve_user_id(self, user_id: str) -> str | None:
        """Resolve to stored spelling, including users added since config load."""
        from .lib.user_ids import user_id_index

        # Callers may replace or mutate users; a cached index would go stale.
        return user_id_index(self.users).get(user_id.casefold())

    def get_user(self, nc_username: str) -> UserConfig | None:
        """Get user config by Nextcloud username. Returns None if user not configured."""
        from istota.browser.owner import ISOLATED_PROFILE

        user_id = self.resolve_user_id(nc_username)
        # A person by this name would share a cookie jar with every isolated task.
        if user_id == ISOLATED_PROFILE:
            return None
        return self.users.get(user_id)

    def find_user_by_email(self, email_address: str) -> str | None:
        """Find user_id by email address. Returns None if not found."""
        email_lower = email_address.lower()
        for user_id, user_config in self.users.items():
            if email_lower in [e.lower() for e in user_config.email_addresses]:
                return user_id
        return None

    def find_user_by_sms_number(self, phone_number: str) -> str | None:
        """Return the user bound to an exact E.164 number, if any.

        An empty or non-E.164 argument answers ``None`` rather than matching
        the first user with no binding — `sms_phone_number` defaults to `''`,
        so a bare equality test turns "no number" into "every unbound user",
        and this answer decides which user an inbound message acts as.
        """
        from .user_profiles import is_e164
        if not is_e164(phone_number):
            return None
        for user_id, user_config in self.users.items():
            if user_config.sms_phone_number == phone_number:
                return user_id
        return None

    def sms_phone_number_for(self, user_id: str) -> str | None:
        """Return a user's current SMS binding, or ``None`` when unset."""
        user = self.users.get(user_id)
        if user is None or not user.sms_phone_number:
            return None
        return user.sms_phone_number

    def is_trusted_email_sender(
        self, user_id: str, sender_email: str, conn: "sqlite3.Connection | None" = None,
        *, include_own_addresses: bool = True,
    ) -> bool:
        """Check if sender is trusted for the given user.

        Trusted = user's own email addresses OR matches trusted_email_senders
        config patterns OR exists in runtime trusted_email_senders DB table.

        ``include_own_addresses=False`` drops the first of those. A caller that
        is *asking about* the own-address claim itself — the sender-match
        confirmation gate, whose route is defined by that same match — would
        otherwise get a circular True and never fire (ISSUE-227). The remaining
        two branches still answer: both are trust the operator or the user
        granted deliberately, rather than trust the unauthenticated ``From:``
        header asserted for itself.
        """
        from fnmatch import fnmatch

        user = self.users.get(user_id)
        if not user:
            return False

        sender_lower = sender_email.lower()

        if include_own_addresses and sender_lower in [e.lower() for e in user.email_addresses]:
            return True

        for pattern in user.trusted_email_senders:
            if fnmatch(sender_lower, pattern.lower()):
                return True

        # Check runtime-managed trusted senders in DB
        if conn is not None:
            from . import db
            if db.is_sender_trusted_in_db(conn, user_id, sender_lower):
                return True

        return False

    def is_sender_named_as_trusted(
        self, user_id: str, sender_email: str, conn: "sqlite3.Connection | None" = None,
    ) -> bool:
        """Whether the user named this exact address as trusted.

        Narrower than :meth:`is_trusted_email_sender`: an own address does not
        count, and neither does a config pattern, since ``*@corp.com`` says
        nothing about any one sender. The runtime table counts whole, because
        ``!trust`` and ``yes trust`` write exact addresses.
        """
        user = self.users.get(user_id)
        if not user:
            return False

        sender_lower = sender_email.lower()

        for entry in user.trusted_email_senders:
            if is_trust_pattern(entry):
                continue
            if entry.lower() == sender_lower:
                return True

        if conn is not None:
            from . import db
            if db.is_sender_trusted_in_db(conn, user_id, sender_lower):
                return True

        return False

    def is_quiet_email_sender(
        self, user_id: str, sender_email: str, conn: "sqlite3.Connection | None" = None,
    ) -> bool:
        """Check whether ``sender_email`` is on the user's quiet-senders list.

        Quiet = mail is filed silently (marked processed, left in INBOX), with
        no task and no session. fnmatch over the user's ``quiet_email_senders``
        patterns.

        Deliberately unlike :meth:`is_trusted_email_sender`: it does NOT
        implicitly match the user's own addresses (you never want your own mail
        silently dropped) and has no *dedicated* runtime table (there is no
        ``add_quiet_sender`` equivalent).

        It DOES read the user's ``quiet_email_senders`` from the live
        ``user_profiles`` row when a DB is configured — same as
        :meth:`is_module_enabled` — so a pattern added via ``/settings`` or
        ``istota user ensure`` takes effect on the next poll without a daemon
        restart. Falls back to the in-memory ``UserConfig`` on the init/test
        paths or an unseeded row. ``conn`` is reused for the read when given.
        """
        from fnmatch import fnmatch

        patterns: list[str] | None = None
        if self.db_path is not None and Path(self.db_path).exists():
            try:
                from . import user_profiles as _up
                profile = _up.get_profile(Path(self.db_path), user_id, conn=conn)
            except Exception as e:  # pragma: no cover - defensive
                logger.debug("is_quiet_email_sender DB read failed: %s", e)
                profile = None
            if profile is not None:
                patterns = profile.quiet_email_senders or []

        if patterns is None:
            user = self.users.get(user_id)
            if not user:
                return False
            patterns = user.quiet_email_senders

        sender_lower = sender_email.lower()
        for pattern in patterns:
            if fnmatch(sender_lower, pattern.lower()):
                return True
        return False

    def briefing_email_html_for(self, user_id: str) -> bool:
        """Whether this user's briefing email is sent as HTML + plain multipart.

        Default on — the point of the feature is clickable article links, and
        the plain-text part is always present so nothing is lost for a
        plain-only client. Off sends the plain part alone, links kept as
        ``Label (URL)``. Unknown users default on (matches the docker auto-seed path,
        as with :meth:`is_module_enabled`).
        """
        user = self.users.get(user_id)
        if user is None:
            return True
        return bool(getattr(user, "briefing_email_html", True))

    @property
    def caldav_url(self) -> str:
        """CalDAV base URL.

        An explicit ``[caldav] url`` wins (external CalDAV server); otherwise
        derived from the Nextcloud URL. Empty when neither is configured, which
        makes the calendar gate a no-op (graceful).
        """
        if self.caldav.url:
            return self.caldav.url.rstrip("/")
        if not self.nextcloud.url:
            return ""
        base = self.nextcloud.url.rstrip("/")
        return f"{base}/remote.php/dav"

    @property
    def caldav_username(self) -> str:
        """CalDAV username — explicit ``[caldav]`` override else the NC username."""
        if self.caldav.username:
            return self.caldav.username
        return self.nextcloud.username

    @property
    def caldav_password(self) -> str:
        """CalDAV password — explicit ``[caldav]`` override else the NC app password."""
        if self.caldav.password:
            return self.caldav.password
        return self.nextcloud.app_password

    @property
    def carddav_url(self) -> str:
        if not self.nextcloud.url:
            return ""
        return f"{self.nextcloud.url.rstrip('/')}/remote.php/dav"

    @property
    def carddav_username(self) -> str:
        return self.nextcloud.username

    @property
    def carddav_password(self) -> str:
        return self.nextcloud.app_password

    @property
    def local_user_id(self) -> str:
        """The single local user id for ``[web] auth = "none"``.

        Prefers the sole configured user, else the sole admin user, else
        ``"local"``. Only meaningful in no-auth mode where there is exactly one
        user by construction.
        """
        if len(self.users) == 1:
            return next(iter(self.users))
        if self.users:
            # Deterministic pick if somehow multiple are configured.
            return sorted(self.users)[0]
        if self.admin_users:
            return sorted(self.admin_users)[0]
        return "local"

    def effective_user_max_fg_workers(self, user_id: str) -> int:
        """Effective max fg workers for a user (per-user override > global default)."""
        uc = self.get_user(user_id)
        if uc and uc.max_foreground_workers > 0:
            return uc.max_foreground_workers
        return self.scheduler.user_max_foreground_workers

    def effective_user_max_bg_workers(self, user_id: str) -> int:
        """Effective max bg workers for a user (per-user override > global default)."""
        uc = self.get_user(user_id)
        if uc and uc.max_background_workers > 0:
            return uc.max_background_workers
        return self.scheduler.user_max_background_workers

    def is_module_enabled(
        self,
        user_id: str,
        module: str,
        *,
        conn: "sqlite3.Connection | None" = None,
    ) -> bool:
        """Check whether a module is enabled for a user.

        Modules are on by default. Returns False only when the user has an
        explicit ``disabled_modules`` entry for this module. Unknown users
        default to True so docker auto-seeding doesn't block first-login
        access.

        Reads from the ``user_profiles`` DB row when a DB is configured so
        that web / scheduler / skill subprocesses all see the same value
        without waiting for a config reload. Falls back to the in-memory
        ``UserConfig`` for the init / test paths where the DB may not exist
        yet, or when the row hasn't been seeded.

        Pass ``conn`` to reuse an existing framework-DB connection — hot
        per-tick loops in the scheduler already hold one and would
        otherwise open a fresh sqlite connection per call (the FD churn
        that produced "unable to open database file" / EMFILE).
        """
        from .modules import EXPERIMENTAL_MODULES, MODULE_NAMES, module_available
        if module not in MODULE_NAMES:
            logger.debug("is_module_enabled: unknown module %r", module)
            return False

        # Dependency gate: a module whose optional extra isn't installed (e.g.
        # `money` without beancount) is unavailable — hidden from the web UI and
        # skipped by the scheduler — so a lean install that omits the extra
        # doesn't show a broken tab or crash on first use. Runs before the DB
        # read so a missing extra short-circuits without a lookup.
        if not module_available(module):
            return False

        # Experimental modules stay dark until the operator opts in via
        # `[experimental] features = ["module_<name>"]`. This runs before
        # the per-user opt-out check so a disabled experimental module
        # short-circuits without a DB lookup.
        flag = EXPERIMENTAL_MODULES.get(module)
        if flag and not self.experimental.is_enabled(flag):
            return False

        if self.db_path is not None and Path(self.db_path).exists():
            try:
                from . import user_profiles as _up
                profile = _up.get_profile(Path(self.db_path), user_id, conn=conn)
            except Exception as e:  # pragma: no cover - defensive
                logger.debug("is_module_enabled DB read failed: %s", e)
                profile = None
            if profile is not None:
                return module not in (profile.disabled_modules or [])

        uc = self.users.get(user_id)
        if uc is None:
            return True
        return module not in (uc.disabled_modules or [])

    def resolve_user_timezone(
        self,
        user_id: str,
        *,
        conn: "sqlite3.Connection | None" = None,
        default: str = "UTC",
    ) -> str:
        """Return the user's timezone string (IANA name), or ``default`` when
        they never chose one.

        Prefers the live ``user_profiles`` DB row over the in-memory
        ``UserConfig`` so web-UI timezone edits take effect on the next task
        without a scheduler restart (ISSUE-099). A row is authoritative even
        when it holds '', a zone never chosen (#978); only a user with no row
        falls back to the in-memory config. Mirrors ``is_module_enabled``'s
        DB-read pattern, including the optional ``conn`` for hot loops that
        already hold a framework-DB connection (avoids per-call FD churn on the
        FUSE-backed mount).

        ``default=""`` is how `ISTOTA_USER_TZ` tells never chosen from a chosen
        ``UTC``; every clock keeps the ``"UTC"`` default.

        Does NOT validate the zone name — callers that need a ``tzinfo`` wrap
        the result in ``ZoneInfo`` and own the invalid-name fallback, so this
        helper stays usable by code that only needs the string.
        """
        if self.db_path is not None and Path(self.db_path).exists():
            try:
                from . import user_profiles as _up
                profile = _up.get_profile(Path(self.db_path), user_id, conn=conn)
            except Exception as e:  # pragma: no cover - defensive
                logger.debug("resolve_user_timezone DB read failed: %s", e)
                profile = None
            if profile is not None:
                return profile.timezone or default

        uc = self.users.get(user_id)
        return (uc.timezone if uc else "") or default

    # ------------------------------------------------------------------
    # The credential vault's operator-set path
    # ------------------------------------------------------------------
    #
    # Read through the accessor, never off the `UserConfig` attribute. Not
    # because anything outranks it any more — nothing does, the table that used
    # to is gone — but because it is *one of four* rules and the only one
    # written in TOML: `storage.vault_location_for` asks this first and then
    # falls through to the stored filename, the only file in the folder, and a
    # refusal. A consumer that reads the attribute is a consumer that sees a
    # folder vault as no vault at all, which is the failure class that looks
    # like nothing is wrong.
    # `tests/test_vault_removal.py::TestConfigIsTheOnlyReaderOfTheRawField`
    # sweeps `src/` for the attribute rather than naming the consumers.

    def vault_path_for(self, user_id: str) -> str:
        """The KDBX path an operator configured for this user, or `""`.

        Empty is the ordinary answer and means the folder decides — see
        `storage.vault_location_for`, whose first rule this is. The value is
        returned **as written**: resolving it, and refusing it, is
        `storage.resolve_user_vault_path`'s job, and a second opinion here
        would be a second copy of a containment rule. In particular a
        blank-but-present value is returned as written and is a *configured*
        path that resolves to nothing, which is why no caller may `.strip()`
        it into "unconfigured".

        The `conn` parameter went with the database read: this used to merge a
        stored row over the TOML field, and callers inside an open transaction
        passed their own connection to avoid the 30s busy-timeout hazard. The
        table is dropped, so the argument had no caller left — removed rather
        than kept as a no-op, since a connection parameter on a function that
        opens nothing is a claim about the function that is no longer true.
        """
        user = self.users.get(user_id)
        raw = getattr(user, "vault_path", "") if user is not None else ""
        return raw if isinstance(raw, str) else ""

    def any_vault_configured(self) -> bool:
        """Does **any** user on this deployment have a vault, in one read.

        The scheduler's gate asks this on every dispatch tick, and
        `any(self.vault_path_for(u) for u in self.users)` is the wrong shape for
        that: `any` short-circuits on the first truthy value, so it is cheap
        exactly when somebody has a vault and costs one database open *per user*
        when nobody does — which is every deployment by default, for ever.

        **The question it asks is now "is there a stored vault passphrase"**,
        and that is the enable rather than a proxy for it: a vault is a file in
        the folder *and* a passphrase, the passphrase is the half that cannot
        become true by accident, and a file with no passphrase can be read by
        nothing. It is one read of a small table where the path half would be a
        directory listing per user. An operator's `[users.<id>] vault_path` is
        still asked first, because it needs no database at all.

        Degrades to the TOML answer rather than switching a configured vault
        off — the safe direction, since the other one is a deployment that
        silently stops applying a file the user is still editing.
        """
        for user in self.users.values():
            raw = getattr(user, "vault_path", "")
            if isinstance(raw, str) and raw:
                return True
        if self.db_path is None or not Path(self.db_path).exists():
            return False
        try:
            from istota.credentials import store as secrets_store  # noqa: PLC0415 - import cost
            from istota.credentials.vault_retire import VAULT_PASSPHRASE_KEY, VAULT_PASSPHRASE_SERVICE
            return secrets_store.any_user_has_secret(
                Path(self.db_path), VAULT_PASSPHRASE_SERVICE, VAULT_PASSPHRASE_KEY
            )
        except Exception as e:  # pragma: no cover - defensive
            logger.debug("vault passphrase lookup failed: %s", e)
            return False


    def available_capabilities(self, user_id: str | None = None) -> set[str]:
        """Backing-service capabilities currently available to this user.

        The single map from a capability name to the config flag that enables
        it. A skill declaring ``requires_capability: [name]`` in its frontmatter
        is folded into the effective disabled set when its capability isn't
        listed here (see skills._loader.effective_disabled_skills). These
        default off, so on an install that deploys neither the headless browser
        nor the devbox container their skills drop out of selection and the
        on-demand menu automatically. Adding a new
        service-backed skill = declare the capability here + in its frontmatter.

        ``devbox`` is per user, so it is absent when no user is named. The rest
        are the deployment's.
        """
        caps: set[str] = set()
        if self.browser.enabled:
            caps.add("browser")
        if user_has_devbox(self, user_id):
            caps.add("devbox")
        if self.whatsapp.enabled:
            caps.add("whatsapp")
        # Without a Nextcloud every verb of the nextcloud skill would fail.
        if self.nextcloud_enabled:
            caps.add("nextcloud")
        # An app name the skill does not know is ignored, so it alone turns
        # nothing on. An app whose key only the daemon holds counts, since the
        # daemon built the menu with it (#772).
        if any(name in SERVARR_APPS for name in self.servarr.apps) or self.servarr.daemon_keyed_apps:
            caps.add("servarr")
        # A web UI with no public address has no link a user could open.
        from istota.webui.origin import web_ui_url

        if web_ui_url(self) is not None:
            caps.add("web")
            if self.relics.enabled:
                caps.add("relics")
        return caps

    def is_admin(self, user_id: str) -> bool:
        """Check if user has admin privileges.

        An empty admin set makes everyone admin only while at most one user is
        configured, where that is the same as the one user being admin. With
        more users it makes nobody admin (#745): a missing or emptied admins
        file must not hand every user unsandboxed cron commands, subtasks and
        the forge token. ``security.admins`` in doctor reports that state.
        """
        if not self.admin_users:
            return len(self.users) <= 1
        return self.is_named_admin(user_id)

    def is_named_admin(self, user_id: str) -> bool:
        """Explicit admin membership; an empty list grants nothing."""
        return user_id.casefold() in {admin.casefold() for admin in self.admin_users}

    def is_shared_kv_writer(self, user_id: str) -> bool:
        """Authoritative gate for shared_kv writes. Fail-closed.

        Deliberately asymmetric to :meth:`is_admin`: an empty admin allowlist
        authorizes NOBODY here (mirroring ``web_app._user_is_web_admin``),
        even on a single-user config where ``is_admin`` still says everyone. Content written to ``shared_kv`` flows into other
        users' briefing prompts (a prompt-injection surface), so a blank admins
        file must not silently make every user a shared-content writer.
        Returns True iff ``admin_users`` is non-empty and ``user_id`` is in it.
        Do not collapse this into ``is_admin``.
        """
        return self.is_named_admin(user_id)


def stored_user_ids(conn) -> set[str]:
    """Every user id the ``load_config`` DB overlays add to ``config.users``.

    The same three tables ``_apply_user_profiles``, ``_apply_user_resources``
    and ``_apply_user_briefings`` read, so a process that loaded config without
    them counts users as the daemon does.
    """
    ids: set[str] = set()
    for table in ("user_profiles", "user_resources", "briefing_configs"):
        ids.update(row[0] for row in conn.execute(f"SELECT DISTINCT user_id FROM {table}"))
    return ids


def is_admin_with_stored_users(
    config: "Config", user_id: str, stored_ids: set[str] | None,
) -> bool:
    """:meth:`Config.is_admin` for a config loaded without the DB overlays.

    ``stored_ids`` is :func:`stored_user_ids`; ``None`` means it could not be
    read, and then only a named admin is one, since the user count that
    decides the empty-set fallback is unknown (#745).
    """
    if not config.admin_users and stored_ids is None:
        return False
    return with_stored_users(config, stored_ids or ()).is_admin(user_id)


def with_stored_users(config: "Config", stored_ids: Iterable[str]) -> "Config":
    """A copy whose ``users`` also has an empty entry for each of ``stored_ids``
    it lacks, for a check that asks only who exists."""
    users = {uid: UserConfig() for uid in stored_ids}
    users.update(config.users)
    return _dc_replace(config, users=users)


def load_admin_users(path: str | None = None) -> set[str]:
    """Load admin user IDs from a plain-text file.

    File format: one user ID per line, # comments, blank lines ignored.
    Returns empty set if file doesn't exist. Empty-set semantics are
    asymmetric: Config.is_admin treats empty as "all users admin" only on a
    config with at most one user and as "nobody" otherwise, while the web
    admin dashboard fails closed.

    Args:
        path: Override file path. If None, checks ISTOTA_ADMINS_FILE env var,
              then falls back to /etc/istota/admins. The stack sets
              ISTOTA_ADMINS_FILE to the config directory's `admins`. A
              WARNING is logged when the resolved path is missing so silent
              fail-closed admin in the web UI is visible in the log.
    """
    explicit_path = path is not None
    env_var_set = "ISTOTA_ADMINS_FILE" in os.environ
    if path is None:
        path = os.environ.get("ISTOTA_ADMINS_FILE", "/etc/istota/admins")
    admins_path = Path(path)
    if not admins_path.exists():
        if not explicit_path:
            if env_var_set:
                logger.warning(
                    "admins_file_missing path=%s (ISTOTA_ADMINS_FILE set but file absent — "
                    "web admin dashboard will fail closed)",
                    path,
                )
            else:
                # DEBUG, not INFO: fires on every subprocess config load
                # (feeds/money facades call load_config()) where
                # ISTOTA_ADMINS_FILE isn't propagated. The env-var-set-but-
                # missing case above stays WARNING — that's a real misconfig.
                logger.debug(
                    "admins_file_default_missing path=%s (ISTOTA_ADMINS_FILE not set; "
                    "no web admins will be recognized)",
                    path,
                )
        return set()
    admins = set()
    for line in admins_path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            admins.add(line)
    return admins


def _parse_briefing_specs(
    entries: "list | None", path: tuple[str, ...] = ("default_briefings",),
) -> list[BriefingConfig]:
    """Parse ``[[briefings]]`` / ``[[default_briefings]]`` TOML entries.

    Shared by ``_parse_user_data`` (per-user briefings) and the top-level
    ``[[default_briefings]]`` parse so both accept the same
    name/cron/output/blocks shape.

    Legacy ``components =`` authoring is retired (retire-legacy-briefing-
    components spec): a stray ``components`` key is ignored with a one-line
    warning. The in-memory ``components`` field survives only as a
    migration-read carrier populated from the DB, never from TOML.
    """
    briefings: list[BriefingConfig] = []
    for index, b in enumerate(entries or []):
        if not isinstance(b, dict):
            report_problem(
                "discarded", (*path, str(index)),
                "[[%s]] entry is not a table; ignoring", ".".join(path),
            )
            continue
        if "components" in b:
            report_problem(
                "retired", (*path, str(index), "components"),
                "briefing %r: TOML `components =` authoring is retired and ignored; "
                "use `blocks` instead",
                b.get("name", "?"),
            )
        raw_blocks = b.get("blocks", [])
        if isinstance(raw_blocks, list):
            from istota.briefings.models import validate_block_options

            for block in raw_blocks:
                if isinstance(block, dict) and isinstance(block.get("options"), dict):
                    validate_block_options(block["options"])
        briefings.append(BriefingConfig(
            name=b.get("name", ""),
            cron=b.get("cron", ""),
            title=b.get("title", ""),
            conversation_token=b.get("conversation_token", ""),
            output=b.get("output", "talk"),
            # Keep authored definitions; the seeder supplies content defaults.
            blocks=list(raw_blocks) if isinstance(raw_blocks, list) else [],
        ))
    return briefings


def _parse_shared_block_specs(entries: "list | None") -> list[BriefingSharedBlock]:
    """Parse ``[[briefings.shared_blocks]]`` TOML entries into dataclasses.

    Fail-soft: a non-dict entry, or one missing ``name``/``cron``, is skipped
    with a warning. ``sources`` is a raw ``[{kind, config}]`` passthrough —
    validation (allowed kinds) happens at generation time, matching how per-user
    briefing blocks defer normalisation to the seeder.
    """
    blocks: list[BriefingSharedBlock] = []
    for index, b in enumerate(entries or []):
        path = ("briefings", "shared_blocks", str(index))
        if not isinstance(b, dict):
            report_problem("discarded", path, "[[briefings.shared_blocks]] entry is not a table; ignoring")
            continue
        name = b.get("name", "")
        cron = b.get("cron", "")
        if not name or not cron:
            report_problem(
                "discarded", path,
                "[[briefings.shared_blocks]] entry %r missing name/cron; ignoring",
                name or "?",
            )
            continue
        from istota.briefings.models import briefing_cron_runs

        # Seeded as written, a cron the scheduler cannot evaluate stopped every
        # shared block on every tick (ISSUE-1089).
        if not briefing_cron_runs(cron):
            report_problem(
                "discarded", path,
                "[[briefings.shared_blocks]] entry %r: cron is not a cron schedule; ignoring",
                name,
            )
            continue
        if b.get("render_mode") == "agent":
            from istota.briefings.models import validate_shared_block_payload

            try:
                validate_shared_block_payload(b)
            except ValueError as exc:
                report_problem(
                    "discarded", path,
                    "[[briefings.shared_blocks]] agent entry %r: %s; ignoring", name, exc,
                )
                continue
        raw_sources = b.get("sources", [])
        directive = b.get("directive")
        blocks.append(BriefingSharedBlock(
            name=name,
            cron=cron,
            title=b.get("title", ""),
            directive=directive if isinstance(directive, str) and directive else None,
            render_mode=b.get("render_mode", "synthesis"),
            enabled=bool(b.get("enabled", True)),
            trusted=bool(b.get("trusted", False)),
            sources=list(raw_sources) if isinstance(raw_sources, list) else [],
        ))
    return blocks


def _parse_user_data(user_data: dict, user_id: str) -> UserConfig:
    """Parse a user data dict (from main config or per-user file) into UserConfig."""
    from istota.push.preferences import validate_inbox_categories

    if "default_briefings" in user_data:
        report_problem("retired", ("users", user_id, "default_briefings"),
                       "default_briefings is migration input only; use All users delivery preferences")
    # Retired input: imported once into briefing_configs by
    # `user_briefings.import_from_user_configs`, never scheduled from here.
    if "briefings" in user_data:
        report_problem(
            "retired", ("users", user_id, "briefings"),
            "[users.%s.briefings] is retired. Its entries were imported into the "
            "briefings database; remove them from config.toml.", user_id,
        )
    legacy_briefing_seeds = _parse_briefing_specs(
        user_data.get("briefings", []), ("users", user_id, "briefings"),
    )

    # Parse resources. After the Resources sunset only ``folder`` (and the
    # internal ``shared_file``) are live; obsolete credential types
    # (karakeep, monarch, ...) are absorbed into the secrets table by
    # _migrate_obsolete_resources, and ``base_url`` / ``api_key`` flow into
    # ``extra`` rather than flat fields.
    _resource_known_keys = {"type", "path", "name", "permissions"}
    resources = []
    for r in user_data.get("resources", []):
        extra = {k: v for k, v in r.items() if k not in _resource_known_keys}
        resources.append(ResourceConfig(
            type=r.get("type", ""),
            path=r.get("path", ""),
            name=r.get("name", ""),
            permissions=r.get("permissions", "read"),
            extra=extra,
            _allow_obsolete=True,
        ))

    # Backward-compat: migrate reminders_file string to a resource
    reminders_file = user_data.get("reminders_file", "")
    if reminders_file:
        resources.append(ResourceConfig(
            type="reminders_file",
            path=reminders_file,
            name="Reminders",
            permissions="read",
        ))

    # Parse credential sections as resources (server-side only, not synced to Nextcloud)
    monarch_data = user_data.get("monarch", {})
    if monarch_data.get("session_token"):
        resources.append(ResourceConfig(
            type="monarch",
            name="Monarch Money",
            extra={k: v for k, v in monarch_data.items()},
            _allow_obsolete=True,
        ))

    # Validated here rather than taken raw: this number is the credential that
    # decides which user an inbound SMS acts as, and the `[users.X]` block is
    # the Docker entrypoint's path into `UserConfig`. It was the one writer of
    # `sms_phone_number` that read nothing, so a number set this way was
    # silently ignored and the binding simply did not exist.
    if "email_reply_routing" in user_data:
        # Retired with the origin reply routing it chose between: a reply to
        # mail the bot sent is a turn in the thread's own room.
        report_problem(
            "retired", ("users", user_id, "email_reply_routing"),
            "[users.%s] email_reply_routing is no longer used and is ignored", user_id,
        )

    from .user_profiles import normalize_sms_phone_number, validate_correspondent_scopes
    sms_phone_number = normalize_sms_phone_number(
        user_data.get("sms_phone_number", ""), allow_empty=True,
    )
    try:
        correspondent_scopes = validate_correspondent_scopes(
            user_data.get("correspondent_scopes", []),
        )
    except ValueError as exc:
        raise ValueError(f"[users.{user_id}] {exc}") from None

    if "vault_path" in user_data:
        report_problem(
            "retired", ("users", user_id, "vault_path"),
            "[users.%s] vault_path is retired; it is read only for credential migration", user_id,
        )
    return UserConfig(
        display_name=user_data.get("display_name", user_id),
        full_name=" ".join(str(user_data.get("full_name") or "").split()),
        email_addresses=user_data.get("email_addresses", []),
        sms_phone_number=sms_phone_number,
        timezone=user_data.get("timezone", ""),
        legacy_briefing_seeds=legacy_briefing_seeds,
        resources=resources,
        log_channel=user_data.get("log_channel", ""),
        alerts_channel=user_data.get("alerts_channel", ""),
        max_foreground_workers=user_data.get("max_foreground_workers", 0),
        max_background_workers=user_data.get("max_background_workers", 0),
        disabled_skills=user_data.get("disabled_skills", []),
        trusted_email_senders=user_data.get("trusted_email_senders", []),
        quiet_email_senders=user_data.get("quiet_email_senders", []),
        disabled_modules=user_data.get("disabled_modules", []),
        correspondent_scopes=correspondent_scopes,
        routing=dict(user_data.get("routing", {}) or {}),
        default_destination=user_data.get("default_destination", "talk") or "talk",
        # No `or` fallback: "" is a meaningful value here (follow the floor),
        # not an absent one.
        outbound_approval=str(user_data.get("outbound_approval", "") or ""),
        answer_unknown_senders=_on_off_setting(user_data.get("answer_unknown_senders", "")),
        correspondent_user_md=_on_off_setting(user_data.get("correspondent_user_md", "")),
        mail_model=str(user_data.get("mail_model") or "").strip(),
        answers_to=_answers_to_value(user_id, user_data.get("answers_to", "")),
        answers_to_room=str(user_data.get("answers_to_room") or "").strip(),
        send_from_own_address=bool(user_data.get("send_from_own_address", False)),
        external_turn_display=str(
            user_data.get("external_turn_display", "collapsed") or "collapsed",
        ),
        briefing_email_html=bool(user_data.get("briefing_email_html", True)),
        show_nav_unread_badges=bool(user_data.get("show_nav_unread_badges", False)),
        chat_read_on_view=bool(user_data.get("chat_read_on_view", True)),
        push_chat_alerts=str(user_data.get("push_chat_alerts", "alerts")),
        push_preview=bool(user_data.get("push_preview", True)),
        push_inbox_categories=validate_inbox_categories(user_data.get("push_inbox_categories", {})),
        timezone_follow_location=bool(
            user_data.get("timezone_follow_location", False)
        ),
        vault_path=_vault_path_value(user_id, user_data.get("vault_path", "")),
    )


def _answers_to_value(user_id: str, raw: object) -> str:
    """``answers_to`` when it names a user or a group, or ``""`` with a warning.

    Shape only, as there is no database here: `keepers.keeping_for` asks whether
    the holder can keep anything. Discarded rather than raised, since a normal
    account loses nothing and the web app that would correct it loads this file.
    """
    from .notifications.keepers import parse_answers_to

    value = raw.strip() if isinstance(raw, str) else raw
    if not value:
        return ""
    if isinstance(value, str) and parse_answers_to(value):
        return value
    report_problem(
        "discarded", ("users", user_id, "answers_to"),
        "[users.%s] answers_to is not user:<user id> or group:<group id>; ignoring it", user_id,
    )
    return ""


def _vault_path_value(user_id: str, raw: object) -> str:
    """``vault_path`` as a string, or ``""`` with a warning.

    Coerced rather than taken raw because this is the value
    ``storage.resolve_user_vault_path`` builds a ``Path`` from, and ``Path(7)``
    raises ``TypeError`` out of a resolver whose contract is that it never
    raises. Not stripped: the resolver reads a blank-but-present value as
    unconfigured on its own, and a path with meaningful surrounding whitespace
    is not this function's to rewrite.
    """
    if isinstance(raw, str):
        return raw
    if raw in (None, ""):
        return ""
    report_problem(
        "discarded", ("users", user_id, "vault_path"),
        "[users.%s] vault_path is not a string (%s); the vault is off for this "
        "user", user_id, type(raw).__name__,
    )
    return ""


#: What a `shim_commands` entry may look like. A shim's name becomes a filename
#: in a directory on the model's PATH.
_SHIM_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")

#: Names `shim_commands` may not carry, whatever an operator writes, because
#: shimming one breaks machinery the *sandbox* depends on rather than merely
#: routing a build somewhere unexpected. See the refusal's own comment.
#:
#: `make` is deliberately absent: it is a routing judgement about Makefiles, and
#: an operator who knows theirs may make it.
_UNSHIMMABLE_COMMANDS = frozenset({
    # The sandbox starts its own network bridge with the interpreter, inside the
    # namespace, with the model's PATH in force.
    "python", "python3",
    # The shells and `env` are how every wrapped command is invoked in the first
    # place — the bridge is `/bin/sh -c`, and a shimmed `env` would route the
    # `exec env HTTPS_PROXY=… "$@"` that follows it.
    "sh", "bash", "env",
    # Host-side by design, each with credential machinery the container has no
    # copy of: git's credential helper is registered per task via
    # `GIT_CONFIG_KEY_*`, `gh`, `glab` and `tea` on PATH are the policy wrapper, and
    # `istota-skill` is the skill proxy's client.
    "git", "gh", "glab", "tea", "istota-skill",
})

#: A versioned interpreter is the same refusal. `python3.12` would otherwise
#: walk past the literal names above, and it is the same binary.
_UNSHIMMABLE_RE = re.compile(r"^python\d+(\.\d+)*$")


def _parse_container_block(raw: object) -> dict:
    """Coerce ``[developer.container]`` into ``ContainerConfig`` kwargs.

    Corrects rather than refuses, one WARNING per correction, because
    ``load_config`` runs in the scheduler, the web app, the webhook receiver and
    every host-side skill CLI the proxy spawns per call — a typo here must not
    stop any of them from starting.

    ``backend`` is **retired** and a file still carrying it gets a warning
    rather than silence. Ignoring a key that used to decide where every build
    ran would be the worst of the three options: an operator who wrote
    ``backend = "none"`` to keep work on the host had that honoured until this
    release, and on the next deploy their devbox starts taking the work. Saying
    so on every start is the least this can do, and ``doctor``'s
    ``developer.container.backend`` check repeats it where someone will look.
    """
    base = ("developer", "container")
    if not isinstance(raw, dict):
        if raw:
            report_problem(
                "discarded", base,
                "[developer.container] is not a table; ignoring it. Where "
                "development work runs is derived from [devbox] enabled.",
            )
        return {}

    kwargs: dict = {}

    if "backend" in raw:
        report_problem(
            "retired", (*base, "backend"),
            "[developer.container] backend=%r is retired and ignored. Where "
            "development work runs is now derived from [devbox] enabled "
            "together with developer.enabled and developer.repos_dir, so the "
            "two switches cannot disagree. Delete the key; if you set it to "
            "%r to keep builds on the host, turn [devbox] enabled off instead.",
            raw["backend"], CONTAINER_BACKEND_NONE,
        )

    if "exec_socket_dir" in raw:
        value = raw["exec_socket_dir"]
        if isinstance(value, str) and value.strip().startswith("/"):
            kwargs["exec_socket_dir"] = value.strip().rstrip("/") or "/"
        else:
            report_problem(
                "discarded", (*base, "exec_socket_dir"),
                "[developer.container] exec_socket_dir=%s is not an absolute "
                "path; using the default. A relative socket directory would "
                "anchor on whatever directory the daemon was started in.",
                Value(value),
            )

    for name, caster, floor in (
        ("connect_timeout_seconds", float, 0.1),
        ("idle_timeout_seconds", int, 1),
    ):
        if name not in raw:
            continue
        value = raw[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            report_problem(
                "discarded", (*base, name),
                "[developer.container] %s=%s is not a number; using the default",
                name, Value(value),
            )
            continue
        if not math.isfinite(value):
            # `int(float("inf"))` raises OverflowError and `int(float("nan"))`
            # raises ValueError, and TOML spells both.
            report_problem(
                "discarded", (*base, name),
                "[developer.container] %s=%s is not finite; using the default",
                name, Value(value),
            )
            continue
        kwargs[name] = caster(max(value, floor))

    if "shim_commands" in raw:
        value = raw["shim_commands"]
        if isinstance(value, str) or not isinstance(value, (list, tuple)):
            # A bare string iterates as characters, which would install a shim
            # called `n` and one called `p`. Same failure `sandbox_ro_paths`
            # had, so it gets the same explicit refusal.
            report_problem(
                "discarded", (*base, "shim_commands"),
                "[developer.container] shim_commands=%s is not a list; using "
                "the default set", Value(value),
            )
        else:
            commands: list[str] = []
            for index, entry in enumerate(value):
                entry_path = (*base, "shim_commands", str(index))
                name = str(entry).strip() if isinstance(entry, str) else ""
                # A shim is a file written into a directory on the model's PATH,
                # so the name has to be a bare command and nothing else. A `/`
                # would write outside `{dev_bin}`; a dot-prefix or a shell
                # metacharacter is not a command anyone means.
                if not name or not _SHIM_NAME_RE.match(name):
                    report_problem(
                        "discarded", entry_path,
                        "[developer.container] shim_commands entry %s is not a "
                        "plain command name; skipping it", Value(entry),
                    )
                    continue
                if name in _UNSHIMMABLE_COMMANDS or _UNSHIMMABLE_RE.match(name):
                    # Not a preference. Each of these is machinery the *sandbox*
                    # itself runs, so shimming one breaks tasks that never touch
                    # a build. `build_bwrap_cmd` starts the network bridge as
                    # `python3 {bridge_path}` inside the namespace, through
                    # `/bin/sh -c` and `exec env`, with the model's PATH in
                    # force; git's credential helper is registered per task and
                    # exists only on the host; `gh` and `glab` on PATH are the
                    # policy wrapper; `istota-skill` is the skill proxy's
                    # client. The exec client is itself a Python script, and
                    # several `developer/skill.md` recipes parse forge output
                    # with `python3 -c`.
                    report_problem(
                        "discarded", entry_path,
                        "[developer.container] shim_commands entry %r is refused: "
                        "shimming it would route the sandbox's own machinery into "
                        "the container, which has no copy of it. Leave it on the "
                        "host.",
                        name,
                    )
                    continue
                if name not in commands:
                    commands.append(name)
            kwargs["shim_commands"] = commands

    return kwargs


def container_backend(config: "Config") -> str:
    """Where development work runs on this deployment: ``devbox`` or ``none``.

    The label form of :func:`devbox_container_backend`, for a log line or a
    ``doctor`` detail. Derived from three settings and nothing else, so the
    answer cannot contradict what the Ansible role built.
    """
    return (
        CONTAINER_BACKEND_DEVBOX if devbox_container_backend(config)
        else CONTAINER_BACKEND_NONE
    )


def devbox_users(config: "Config") -> list[str]:
    """``[devbox] users`` as written, or nobody while the devbox is off.

    The one reader of the list. An empty list is nobody, never everybody.
    """
    devbox = getattr(config, "devbox", None)
    if not getattr(devbox, "enabled", False):
        return []
    return list(getattr(devbox, "users", None) or [])


def user_has_devbox(config: "Config", user_id: str | None) -> bool:
    """Did the operator give this user a devbox?

    Configuration, never availability, for the reason in
    :func:`devbox_container_backend`: a listed user whose container is stopped
    has to get the transport's error.
    """
    return bool(user_id) and user_id in devbox_users(config)


def devbox_container_backend(config: "Config") -> bool:
    """Is this deployment routing development work into the devbox?

    **Configuration alone, and deliberately never availability.** Asking
    whether the container is actually up would make a stopped devbox silently
    reroute builds onto the host — the same commands, a different containment
    posture, and no error anywhere. A configured-but-unreachable transport has
    to fail loudly instead, which it does: the shims exit 120 and say why.

    It speaks for the deployment and not for a user: whether *this* user's work
    goes there also takes :func:`user_has_devbox`.

    It also says nothing about whether a *task* may reach the container. That
    is ``"developer" in authorized_skills``, decided in the executor, which is
    where a security decision belongs.

    ``developer.repos_dir`` is in the conjunction because the exec server takes
    it as its containment root; there is nothing to mount and nothing to
    contain without one.
    """
    dev = getattr(config, "developer", None)
    if not getattr(dev, "enabled", False):
        return False
    # Stripped, so a whitespace-only value reads as absent. `doctor`'s
    # re-derivation strips too, and a mismatch between the two produces a
    # permanent false drift FAIL telling an operator to restart a daemon that
    # is already running the right answer. Whitespace is worse than useless
    # here on its own terms as well: the exec server takes this as its
    # containment root.
    if not str(getattr(dev, "repos_dir", "") or "").strip():
        return False
    return bool(getattr(getattr(config, "devbox", None), "enabled", False))


def exec_socket_dir(config: "Config", user_id: str) -> Path | None:
    """The per-user directory holding this user's exec socket, or None.

    The *directory*, never the socket file, is what gets mounted and bound: a
    server restart unlinks and recreates the inode, and a bind mount of the file
    itself strands the other side against a dead target. Same precedent as
    ``devbox_proxy._default_socket_path``.

    **One spelling, and this is it.** Three callers resolve the socket through
    here — the executor's bwrap bind, ``doctor``'s transport check, and the
    devbox skill CLI, which reads it in its own host-side process rather than
    from an environment variable a model could set. ``[devbox]`` carries no
    mirror of the key for that reason.
    """
    dev = getattr(config, "developer", None)
    container = getattr(dev, "container", None)
    parent = getattr(container, "exec_socket_dir", "")
    if not parent or not user_id:
        return None
    return Path(parent) / user_id


def exec_socket_path(config: "Config", user_id: str) -> Path | None:
    """``{exec_socket_dir}/{user_id}/exec.sock``, or None."""
    directory = exec_socket_dir(config, user_id)
    return None if directory is None else directory / EXEC_SOCKET_NAME


#: The socket's filename inside the per-user directory. A constant rather than a
#: setting: both sides compose the path themselves and there is nothing to
#: negotiate, and the shims bake the result in.
EXEC_SOCKET_NAME = "exec.sock"


#: ``executor.CONTROL_DIR_NAME``, restated. `config.py` sits below the executor
#: and is loaded by the daemon, the web app, the webhook receiver, every CLI
#: invocation and every host-side skill CLI the proxy spawns per call — so an
#: import of `istota.executor` here would pull that whole graph (`.brain`
#: included) onto all of them for one string. Held equal by
#: ``tests/test_task_control_dir.py``, the same way `sandbox_cache_sweeper`
#: restates the cache subdirectory names.
_CONTROL_DIR_NAME = ".control"
#: ``executor.RESTRICTED_TEMP_DIR_NAME``, restated for the same reason.
_RESTRICTED_TEMP_DIR_NAME = ".restricted"

#: Said once per process per entry, not once per ``load_config``: the skill proxy spawns a host-side CLI per model tool call and each
#: one loads the config. Keyed on the entry as written, so an operator who
#: narrows one of two overlapping entries still hears about the other.
_RO_PATH_CONTROL_TREE_WARNED: set[str] = set()


def _warn_ro_paths_over_control_tree(config: "Config") -> None:
    """Warn where a ``sandbox_ro_paths`` entry would bind the control tree.

    ``sandbox_ro_paths`` is bound verbatim, and one broad entry has cost this
    project every database once: ``["/srv/app"]`` was the shipped default,
    ``db_path`` and ``module_data_dir`` lived under it, and a single read-only
    bind that mentioned no database exposed the framework DB, every user's
    module DB and the local backups. The masks were the fix for that.

    ``{temp_dir}/.control`` has no mask behind it and cannot have one: a task
    has to *read* its own control directory, which is what the per-task
    ``extra_ro_binds`` entry is for. So the only thing between a broad entry
    and every task of every user's assembled prompt — retrieved memory,
    knowledge facts, conversation history, the request itself — is that nobody
    writes one. This says so at load rather than letting it be found later.

    A warning rather than a refusal, on the same reasoning
    ``_validate_sandbox_ro_paths`` refuses only ``/``: the operator's own
    directory layout is theirs, an entry can overlap for reasons this cannot
    see, and refusing to load would take the daemon down over a bind that is
    otherwise working. Gated on the *requested* ``sandbox_enabled`` flag, not
    the effective one, for the reason the credential pairing above is: nothing
    is bound at all with the sandbox off, and ``effective_sandboxing`` spawns.

    **Once per process per entry**, the way ``_validate_brain_fallback`` is
    and for the same reason: ``load_config`` runs on every host-side skill CLI
    the proxy spawns, which is once per model tool call, and a multi-line
    warning on each of those is noise on a path the model reads rather than a
    notice anybody acts on.

    A **relative** ``temp_dir`` is out of scope and is skipped rather than
    guessed at: ``Path.resolve()`` would answer against the calling process's
    cwd, which differs between the daemon, the web app and a skill CLI, so the
    same config would warn in one process and not another. Nothing forces the
    field absolute and both deploy paths render one.
    """
    if not config.security.sandbox_enabled:
        return
    if not config.security.sandbox_ro_paths:
        return
    if not Path(config.temp_dir).is_absolute():
        logger.debug(
            "[security] sandbox_ro_paths: not checked against the task control "
            "tree, because temp_dir (%s) is relative and would resolve against "
            "this process's working directory", config.temp_dir,
        )
        return
    try:
        control_root = Path(config.temp_dir).resolve() / _CONTROL_DIR_NAME
        restricted_root = Path(config.temp_dir).resolve() / _RESTRICTED_TEMP_DIR_NAME
    except (OSError, ValueError):  # pragma: no cover - an unresolvable temp_dir
        return
    for entry in config.security.sandbox_ro_paths:
        try:
            resolved = Path(entry).resolve()
        except (OSError, ValueError):
            continue
        # Both directions. Above the root binds every user's whole tree; inside
        # it binds one user's, or one task's, which is smaller and no more
        # acceptable — and is the shape a well-meaning "let the model read its
        # own control dir" edit takes.
        if paths_overlap(resolved, control_root):
            # Logged once per process, recorded on every load: a collector
            # asks about this document, not about what this process has said.
            first = entry not in _RO_PATH_CONTROL_TREE_WARNED
            _RO_PATH_CONTROL_TREE_WARNED.add(entry)
            report_problem(
                "warning", ("security", "sandbox_ro_paths"),
                "[security] sandbox_ro_paths entry %r would bind the task "
                "control tree (%s) into every sandbox: the framework writes "
                "each task's assembled prompt, briefing metadata and prepared "
                "image attachments there, and a task could then read every "
                "other task's. Narrow the entry to the directory you actually "
                "need; the control directory a task needs is bound for it "
                "already.",
                entry, control_root,
                log=first,
            )
        elif paths_overlap(resolved, restricted_root):
            first = entry not in _RO_PATH_CONTROL_TREE_WARNED
            _RO_PATH_CONTROL_TREE_WARNED.add(entry)
            report_problem(
                "warning", ("security", "sandbox_ro_paths"),
                "[security] sandbox_ro_paths entry %r would bind the restricted "
                "task temp dirs (%s) into every sandbox: a guest's, a "
                "correspondent's and other restricted tasks' files and pending "
                "operations are there (ISSUE-980). Narrow the entry.",
                entry, restricted_root,
                log=first,
            )


def _validate_sandbox_ro_paths(raw: object) -> list[str]:
    """Coerce ``[security] sandbox_ro_paths`` to a safe list of absolute paths.

    This key went from inert to live (nothing read it from TOML before), so a
    value that used to be harmless now becomes bind mounts. The failure mode
    that matters is a bare string: ``sandbox_ro_paths = "/srv/app"`` is a
    plausible typo, and ``for p in "/srv/app"`` iterates *characters*, so
    ``build_bwrap_cmd`` would ro-bind ``/`` — the entire host, including the
    config file and every other user's data — into the sandbox. Reject rather
    than guess: silently wrapping a string would also mean silently accepting
    the next malformed shape.

    ``/`` is refused outright for the same reason; a mount that broad defeats
    every other bind decision in the function.
    """
    path = ("security", "sandbox_ro_paths")
    if isinstance(raw, str) or not isinstance(raw, (list, tuple)):
        report_problem(
            "discarded", path,
            "[security] sandbox_ro_paths must be a list of paths, got %s — "
            "ignoring it. A bare string would be iterated character by "
            "character and bind-mount the host root.",
            type(raw).__name__,
            level=logging.ERROR,
        )
        return []
    cleaned: list[str] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, str) or not entry.strip():
            report_problem(
                "discarded", (*path, str(index)),
                "[security] sandbox_ro_paths: ignoring non-path entry %r", entry,
                level=logging.ERROR,
            )
            continue
        resolved = Path(entry).resolve()
        if resolved == Path("/"):
            report_problem(
                "discarded", (*path, str(index)),
                "[security] sandbox_ro_paths: refusing to bind the host root "
                "(%r) into the sandbox", entry,
                level=logging.ERROR,
            )
            continue
        cleaned.append(entry)
    return cleaned


CONFIRM_SENDER_MATCH_POLICIES = ("off", "verify", "gate")
# `[email] imap_security` / `smtp_security`; blank infers from the port.
MAIL_SECURITY_MODES = ("", "tls", "starttls")

SEND_AS_LEVELS = ("off", "header", "full")


def _validate_confirm_sender_match(raw: object, authserv_id: str) -> str:
    """Validate ``[email] confirm_sender_match``, raising on anything unusable.

    Accepts the legacy booleans as well as the three names, because this key
    shipped as a bool and both deploy paths still render one: TOML ``false`` and
    ``true`` map to ``off`` and ``gate``, and so do the strings ``"false"`` and
    ``"true"``, which is what Ansible produces when a YAML boolean reaches a
    quoted template slot. Existing deployments therefore keep their exact
    behaviour with no edit.

    Raises rather than warning and falling back, matching
    ``outbound_approval_floor`` and for the same reason: every wrong answer here
    is unsafe in one direction or the other and there is no neutral one to pick.
    Falling back to ``off`` would disable a gate the operator asked for; falling
    back to ``gate`` would hold every self-sent message on an instance that
    deliberately wrote ``off``.

    ``verify`` additionally requires ``authserv_id``. Without it the verdict is
    read off whichever `Authentication-Results` header sat on top, and in the
    case the gate exists for — the MTA no longer stamping — that header is the
    sender's own. Letting `verify` run unscoped would gate on a value the
    attacker writes, which is worse than not gating at all, because it reads as
    protection. Refusing at load is how it "requires" rather than "prefers".
    """
    if isinstance(raw, bool):
        return "gate" if raw else "off"

    value = raw.strip().lower() if isinstance(raw, str) else ""
    if value in ("true", "false"):
        return "gate" if value == "true" else "off"

    if value not in CONFIRM_SENDER_MATCH_POLICIES:
        raise ValueError(
            f"[email] confirm_sender_match = {raw!r} is not valid. Use one of "
            f"{', '.join(CONFIRM_SENDER_MATCH_POLICIES)} (the legacy true/false "
            "still load, as gate and off)."
        )

    if value == "verify" and not authserv_id:
        raise ValueError(
            "[email] confirm_sender_match = \"verify\" requires [email] "
            "authserv_id to be set. Without it the DMARC verdict is read from "
            "whichever Authentication-Results header arrived on top, which the "
            "sender can write — so the gate would be keyed on a value the "
            "sender chooses. Set authserv_id to your receiving MTA's own "
            "authserv-id, or use \"gate\" to hold every self-addressed message."
        )

    return value


def next_sender_match(authserv_id: str, prior: str | None, prior_authserv_id: str) -> str:
    """The ``confirm_sender_match`` to write where nobody stated one (#1412).

    ``prior`` is what the config being replaced has: ``""`` for email without
    the key, None where email was not on. The dataclass default stays ``off``
    for a config written before this, so whatever turns email on writes the key.
    Entering an authserv-id gives ``verify``; an install that does neither keeps
    what it has, ``""`` for no key included.
    """
    authserv_id = authserv_id.strip()
    if prior is None or (authserv_id and authserv_id != prior_authserv_id.strip()):
        return "verify" if authserv_id else "gate"
    if prior == "verify" and not authserv_id:
        return "gate"
    return prior


def settle_sender_match(document: dict, current: dict) -> tuple[dict, str | None]:
    """``document`` with ``confirm_sender_match`` filled in by `next_sender_match`
    where it leaves the key out, and what to tell the operator, if anything.

    ``current`` is the config being replaced. A stated value is never changed;
    an ``off`` the file already had is named when email is turned on over it.
    """
    def email_of(config: dict) -> dict:
        table = config.get("email")
        return table if isinstance(table, dict) else {}

    def text(value: object) -> str:
        return value.strip() if isinstance(value, str) else ""

    def named(value: object) -> str:
        value = str(value).strip().lower()
        return {"true": "gate", "false": "off"}.get(value, value)

    email, before = email_of(document), email_of(current)
    if email.get("enabled") is not True:
        return document, None
    was_on = before.get("enabled") is True
    has_key = "confirm_sender_match" in before
    if "confirm_sender_match" in email:
        if has_key and not was_on and named(email["confirm_sender_match"]) == "off" == named(
            before["confirm_sender_match"]
        ):
            return document, (
                'Email is turned on and [email] confirm_sender_match is "off": mail from a '
                "user's own address is trusted on its From: line alone. Set it to \"gate\" to "
                "have such mail wait for that user's yes."
            )
        return document, None

    prior = named(before["confirm_sender_match"]) if has_key else ("" if was_on else None)
    value = next_sender_match(text(email.get("authserv_id")), prior, text(before.get("authserv_id")))
    if not value:
        return document, None
    if value == prior:
        note = (
            f'[email] confirm_sender_match was left out, so it stays "{value}" as in config.toml. '
            'Write "off" to trust mail from a user\'s own address on its From: line alone.'
        )
        if value == "gate" and text(email.get("authserv_id")):
            note += ' Write "verify" to run mail that passes the mail server\'s check.'
    else:
        why = (
            "Email is turned on" if prior is None else
            "authserv_id is new" if value == "verify" else "authserv_id is gone"
        )
        note = f'{why}, so [email] confirm_sender_match = "{value}" was written: ' + (
            "mail that claims to be from a user runs when the mail server says it passed "
            "the check, and anything else waits for their yes."
            if value == "verify" else
            "every mail that claims to be from a user waits for their yes. Setting "
            'authserv_id and "verify" ends the questions for mail that passes the check.'
        )
    return {**document, "email": {**email, "confirm_sender_match": value}}, note


def authserv_id_is_one_token(value: str) -> bool:
    """Whether ``value`` can be an authserv-id: no whitespace, no delimiter.

    The one rule for the loader's warning and setup's refusal (ISSUE-746). An
    authserv-id is the single token before the semicolon, and the plausible
    mistake is pasting what follows it, an RFC 8601 version number included.
    """
    return not any(ch.isspace() or ch in ';"(' for ch in value)


def _validate_authserv_id(raw: object) -> str:
    """Validate ``[email] authserv_id``, warning rather than raising.

    An authserv-id is a single token. The operator is told to copy it off a real
    ``Authentication-Results`` header, where the very next thing after it may be
    an RFC 8601 version number (``mx.example.com 1;``), so pasting a whole prefix
    is the plausible mistake. Nothing matches such a value and every message then
    reads as ``unstamped`` — loud, so no message is silently mishandled, but with
    nothing pointing at the config value that caused it. This says so once at
    load.

    A warning, not a raise, unlike ``outbound_approval_floor``: that one is a
    security floor whose every wrong answer is unsafe, while a bad value here
    fails toward noise. Trimmed but otherwise passed through, so an operator who
    genuinely has an unusual id keeps it.
    """
    value = raw if isinstance(raw, str) else ""
    value = value.strip()
    if value and not authserv_id_is_one_token(value):
        report_problem(
            "warning", ("email", "authserv_id"),
            "[email] authserv_id = %r contains whitespace or a delimiter. It must "
            "be the single token before the semicolon in your MTA's "
            "Authentication-Results header, without any version number that "
            "follows it. Nothing will match this value, so every message will "
            "report as unstamped.",
            value,
        )
    return value


def _on_off_setting(raw: object) -> str:
    """A `[users.X]` tri-state: a TOML boolean is read as the choice it spells,
    and a string in any case, since `true` or `"Off"` would otherwise resolve as
    unset, and unset `correspondent_user_md` loads `USER.md`."""
    if isinstance(raw, bool):
        return "on" if raw else "off"
    return str(raw or "").strip().lower()


def _validate_outbound_approval_floor(raw: object) -> str:
    """Validate ``[email] outbound_approval_floor``, raising on anything else.

    Deliberately a hard failure rather than the warn-and-fall-back other
    enum-ish keys use (``[web] token_storage``). Every
    wrong answer here is unsafe in one direction or the other and there is no
    neutral one to pick: falling back to ``off`` disables a gate the operator
    asked for, and silently falling back to ``untrusted`` overrides an operator
    who deliberately wrote ``off``. A typo in a security floor should stop the
    process, not pick a policy on the operator's behalf.
    """
    value = raw if isinstance(raw, str) else ""
    value = value.strip()
    if value not in OUTBOUND_APPROVAL_POLICIES:
        raise ValueError(
            f"[email] outbound_approval_floor={raw!r} is not valid. "
            f"Use one of: {', '.join(OUTBOUND_APPROVAL_POLICIES)}."
        )
    return value


def _validate_outbound_approval_default(raw: object, floor: str) -> str:
    """Validate ``[email] outbound_approval_default`` against the settled floor.

    Raises like the floor does, for the same reason. A default below the floor
    is refused rather than clamped: the two keys disagree, and the operator
    should hear it at once rather than find users on a policy neither key says.
    """
    if raw is not None and not isinstance(raw, str):
        raise ValueError(
            f"[email] outbound_approval_default={raw!r} is not valid. "
            f"Use one of: {', '.join(OUTBOUND_APPROVAL_POLICIES)}, "
            "or leave it empty to follow the floor."
        )
    value = (raw or "").strip()
    if not value:
        return ""
    if value not in OUTBOUND_APPROVAL_POLICIES:
        raise ValueError(
            f"[email] outbound_approval_default={raw!r} is not valid. "
            f"Use one of: {', '.join(OUTBOUND_APPROVAL_POLICIES)}, "
            "or leave it empty to follow the floor."
        )
    if below_outbound_floor(value, floor):
        raise ValueError(
            f"[email] outbound_approval_default={value!r} is below "
            f"[email] outbound_approval_floor={floor!r}. Raise the default "
            "to the floor or above, or lower the floor."
        )
    return value


def _valid_task_queue(raw: object) -> str:
    """Validate ``[scheduler] email_task_queue``, warning and defaulting on junk.

    A typo here is invisible and expensive: ``queue`` goes into `tasks` verbatim
    with no CHECK constraint, while `claim_task` and both dispatch scans filter
    on the literal ``'foreground'``/``'background'``. So ``email_task_queue =
    "backgroud"`` produces pending rows no worker is ever spawned for and no
    claim ever matches — every inbound message on the instance sits until
    `fail_ancient_pending_tasks` fails it hours later and tells the user their
    task was cancelled.

    Warn-and-default rather than raise (unlike `outbound_approval_floor`,
    which is a security floor with no safe fallback): both values here are
    safe, and the default is the one this feature exists to choose.
    """
    value = raw.strip() if isinstance(raw, str) else ""
    if value in ("foreground", "background"):
        return value
    report_problem(
        "discarded", ("scheduler", "email_task_queue"),
        "[scheduler] email_task_queue=%r is not a queue; using 'background'. "
        "Valid values are 'foreground' and 'background'.",
        raw,
    )
    return "background"


# Dotted keys the dataclass walk must not touch, each because parsing it takes
# a decision the walk has no way to make. Grouped by what the decision is.
#
# Keeping this list explicit is the whole discipline: a key here is a claim that
# something below reads it, and `tests/test_config_mapper.py` holds the two
# halves together by requiring every entry to name a real field or section.
_PARSED_BY_HAND = frozenset({
    # Collections of dataclasses, built by their own parsers from list-of-table
    # TOML rather than from a field of a declared type.
    "users",
    "default_briefings",
    "briefings.shared_blocks",
    # `[providers.<id>]` over the built-ins (`_providers`), refusing a table
    # per provider rather than the section.
    "providers",
    # `[private_hosts]` keyed by host, whose grants `_settle_private_hosts` sets
    # on each consumer's own field.
    "private_hosts",
    # A stale `[ntfy]` is reported whole; the field holds grants alone.
    "ntfy",

    # Cross-field: `confirm_sender_match = "verify"` is only meaningful with an
    # authserv-id to scope the verdict to, so the validator has to see both.
    "email.confirm_sender_match",
    "email.authserv_id",
    "email.outbound_approval_floor",
    "email.outbound_approval_default",

    # Sections whose sub-structure is not a plain field tree: `[models.aliases]`
    # values are kept verbatim in either of two shapes for the namespace-aware
    # validation loop below, and `[experimental] features` is checked against
    # KNOWN_FEATURES.
    "models",
    "experimental",
})
"""Dotted keys the walk must not touch because something below parses them.

Every entry names a real field on the dataclass tree, which is what
``tests/test_config_mapper.py`` checks -- an entry that stops naming one is a
key nothing reads any more, and the walk would have been the thing to notice.
"""

_RETIRED = frozenset({
    "skills",
    "site.enabled",
    "site.base_path",
    "security.sandbox_admin_db_write",
    # An `extra_hosts` entry is its own private-address grant now.
    "security.network.private_hosts",
    "rooms",
    "devbox.docker_cli",
    # The tool harness is the only path for a `claude_code` request with tools.
    "brain.tool_harness",
    "scheduler.vault_sync_interval",
    # The tmux brain's block; `_retire_tmux_brain` warns about it.
    "brain.tmux",
    # Still honoured, by `_apply_renamed_keys`, which warns in its own terms.
    "scheduler.istota_file_poll_interval",
})
"""Keys that are no longer fields at all, each with its own migration warning.

Held out of the walk so an operator gets the specific line naming what replaced
the key rather than a generic "unrecognised" beside it. The opposite of
:data:`_PARSED_BY_HAND`: an entry here that *does* name a live field is the
error, and the same test checks that direction too.
"""

_NOT_CONFIGURATION = frozenset({
    # Set by the loader itself from the path it resolved, and exported as
    # `ISTOTA_CONFIG_PATH` to every task, cron `command:` job, heartbeat shell
    # command and host-side skill CLI. A file naming a different path would
    # have the daemon read one config and every subprocess read another --
    # breaking the invariant `executor.py` states where it does the export --
    # and `scheduler` derives the triggers directory from it as well.
    "config_path",
    # A test seam deciding where every skill body and skill CLI module is
    # resolved from. `admin_config_view` deliberately excludes it from the
    # config pane as "meaningless to an operator", so an operator who set it
    # would have no surface anywhere showing they had.
    "bundled_skills_dir",
    # Overwritten by `load_admin_users()` a few lines below, so setting it here
    # never did anything. That makes it exactly the false negative the
    # unknown-key report exists to remove, on an authorization-shaped key.
    "admin_users",
    # Process state for the live `user_profiles` refresh: the generation the
    # overlay last applied and when it was last checked.
    "_profile_generation",
    "_profile_checked_at",
    "_profile_refresh_failing",
    "_profile_user_ids",
    "_configured_user_ids",
    # The CLI auth mode this process resolved.
    "_cli_mode",
    "_cli_mode_resolved",
    "_user_registry_complete",
    # What `_settle_servarr_apps` dropped, recorded once the environment is read.
    "servarr.incomplete_apps",
    "servarr.keyless_apps",
    "servarr.daemon_keyed_apps",
    # The exit lists `_settle_vpn` emptied.
    "vpn.emptied_exits",
    # Set by `_settle_private_hosts`. The fold pops an old key before the walk,
    # so the walk's rejection never sees one and the old spelling still grants.
    *(f"{consumer}.private_hosts" for consumer in PRIVATE_HOST_CONSUMERS),
    # Filled in from the user's own Git account. GitLab's and GitHub's stay
    # settable only so that an older install's can still be copied to its users.
    "developer.gitea_token",
    "developer.gitea_username",
    "developer.gitea_default_owner",
    "developer.gitea_reviewer",
    # The resolved providers, the unconfigured brain kinds and what the CLI brain
    # needs of `[security]`, built at load.
    "brain.provider_specs",
    "brain.unconfigured",
    "brain.claude_code.boundary",
})
"""Declared fields that are not settings, and must not be writable from TOML.

Rejected rather than skipped: being a real field is what would otherwise keep
these out of the unknown-key report, so a skip would hand an operator silence
in the one case where nothing else will ever tell them.
"""

_HANDWRITTEN = _PARSED_BY_HAND | _RETIRED

_RENAMED_KEYS = {
    # The one key in the file that had two accepted spellings. The old loader
    # carried it as a nested `get` fallback, which a walk over field names
    # cannot express -- a hook is keyed on the *new* name and never sees the
    # old one. Kept working rather than retired: silently reverting to the
    # default is the failure this whole change is about.
    ("scheduler", "istota_file_poll_interval"): "tasks_file_poll_interval",
}


def _apply_renamed_keys(data: dict, config: "Config") -> None:
    """Honour a key's previous spelling, and say that it moved.

    Runs after the walk so the current spelling always wins where both are
    present. Warns either way, because a config carrying the old name will
    otherwise carry it for years -- the file is rewritten by Ansible on every
    deploy but not on the Docker or hand-written shapes.
    """
    for (section, old), new in _RENAMED_KEYS.items():
        block = data.get(section)
        if not isinstance(block, dict) or old not in block:
            continue
        report_problem(
            "retired", (section, old),
            "[%s] %s was renamed to %s. The old name still works and will be "
            "removed; rename the key.", section, old, new,
        )
        if new in block:
            continue
        target = getattr(config, section, None)
        value = coerce_int(block[old], f"{section}.{old}")
        if target is not None and value is not _KEEP:
            setattr(target, new, value)


def _migrate_workspace_fields(
    data: dict, config: "Config", *, old_mount_spelling: bool,
) -> None:
    """Give a pre-split config the same storage meaning it had before.

    A config naming ``workspace_path`` already uses the split fields, and so
    does one spelling the mount ``workspace_mount_path``, a name that postdates
    the split. Otherwise ``nextcloud_mount_path`` used to mean the workspace
    root and only named a real mount when the Nextcloud URL heuristic said so.
    """
    if not old_mount_spelling:
        return
    if "workspace_path" in data or config.workspace_mount_path is None:
        return
    config.workspace_path = config.workspace_mount_path
    if not config.storage_is_nextcloud:
        config.workspace_mount_path = None
    report_problem(
        "retired", ("nextcloud_mount_path",),
        "nextcloud_mount_path now means the mountpoint only, and is renamed "
        "workspace_mount_path. Set workspace_path to the workspace root; keep "
        "workspace_mount_path only if that path is a real mount."
    )


_LEGACY_FLAT_WHATSAPP_KEYS = (
    "waba_id",
    "phone_number_id",
    "access_token",
    "app_secret",
    "verify_token",
    "graph_api_version",
    "business_timezone",
    "request_timeout_seconds",
    "billing_policy",
    "monthly_service_attempt_limit",
    "proactive_template",
)
"""Every key that used to sit flat on ``[whatsapp]`` and now lives in
``[whatsapp.cloud]``.

``proactive_template`` is in the list and is a *sub-table* rather than a scalar,
which is the entry easiest to leave out: both shipped generators render
``[whatsapp.proactive_template]`` explicitly, so forgetting it would put that
block in the unknown-key report of every deployment there is.

``enabled``, ``provider`` and ``business_phone_number`` are deliberately absent
— they did not move.
"""

_WHATSAPP_CLOUD_SIGNAL_KEYS = (
    "waba_id",
    "phone_number_id",
    "access_token",
    "app_secret",
    "verify_token",
)
"""The keys whose *value* says a config was written for Meta's Cloud API.

Read against the **resolved** ``[whatsapp.cloud]`` table, so a value counts
whether the file wrote it flat or nested. Flat-only was the first version and
it turned the deprecation note into a trap: ``config.example.toml`` tells an
operator to move these keys under ``[whatsapp.cloud]``, and doing so removed
the last flat key, dropped the signal, and silently converted a working Cloud
deployment into a Baileys one — webhook unmounted, every send `unconfigured`,
and doctor reporting OK about it. Where the value sits is a spelling; that it
is a Meta identifier is the fact.

**Non-empty values, never key presence, and the difference decides whether the
default flip breaks every existing deployment.** ``config.toml.j2`` renders
the whole flat block unconditionally, and Docker's old entrypoint did too — a
deployment that has never heard of WhatsApp still has ``waba_id = ""`` — so a
presence test reads every such render as a Cloud deployment, for ever,
including the Baileys ones this spec is for. That is also why the nested read
above cannot misfire: an operator who wants Baileys while keeping a populated
Cloud block through a switch writes ``provider`` explicitly, and an explicit
value is never overridden.

The five are the Meta account's own identifiers and secrets: nothing else can
mean a Cloud deployment, and nothing that is not one can carry them.
``billing_policy``, ``business_timezone``, ``request_timeout_seconds`` and the
template block are excluded for the mirror-image reason — the generators render
all four at their defaults on every deployment, so they carry no information.

The three credentials are in the set as well as the two ids, which the Ansible
shape makes look redundant and does not: under ``istota_use_environment_file``
the role omits the three credential lines entirely and delivers them through
``secrets.env``, so *there* the ids are the whole signal — while a hand-written
or Docker config that set a token and no id is still a Cloud config, and the day
it gets an id it must not change meaning.
"""


def _is_whatsapp_cloud_signal(raw: object) -> bool:
    """Whether one value is evidence of a Cloud deployment.

    Deliberately the same blank-versus-whitespace rule
    :func:`whatsapp_provider_missing_fields` applies, and deliberately tolerant
    of an unquoted number the way ``coerce_str`` is — a hand-written
    ``waba_id = 1234`` is a Cloud config with a missing pair of quotes, and
    reading it as "no signal" would take the deployment's webhook away over a
    TOML nicety. A numeric **zero** is not a signal, since the rule is
    non-empty values and `0` is the numeric spelling of an unset id. A table or
    a list is not one either: neither can be an id.
    """
    if isinstance(raw, bool) or isinstance(raw, (dict, list, tuple)):
        return False
    if isinstance(raw, (int, float)):
        return raw != 0
    return bool(str(raw or "").strip())


def _migrate_whatsapp_flat(data: dict) -> None:
    """Read a pre-adapter ``[whatsapp]`` block as ``[whatsapp.cloud]``.

    Two separate decisions, and keeping them separate is what makes this safe.

    **Where the fields live** is mechanical and unconditional: a flat key that
    moved is rewritten into the nested table whatever ``provider`` says, since a
    value in the wrong place is a value nobody can act on. An explicit
    ``[whatsapp.cloud]`` entry wins over the flat spelling of the same key, and
    the flat key is dropped either way — left in the table it would land in the
    unknown-key report, which is the same noise this exists to prevent.

    **Which provider is selected** is the judgement, and it is only ever made
    for a config that names none: a resolved ``cloud`` block carrying any
    :data:`_WHATSAPP_CLOUD_SIGNAL_KEYS` value is a deployment configured for
    Meta, so it keeps the adapter it has always run rather than silently
    becoming a Baileys install with no session. That is not only a send-path
    concern since Stage 2 — ``whatsapp_webhooks_enabled`` reads ``provider``, so
    without this an existing Cloud deployment stops serving Meta's callback and
    inbound dies with nothing in the log.

    The signal is read **after** the merge and against the nested table, so it
    does not matter which spelling the file used. Reading only the flat keys
    was the first version, and it made the deprecation note a trap: an operator
    who followed it and moved the keys under ``[whatsapp.cloud]`` removed the
    last flat key and converted their own deployment to Baileys, silently.

    Runs **before** the dataclass walk, on the parsed document, because that is
    what leaves the walk with an ordinary nested section to map: every coercion,
    every hook and the unknown-key report keep working, and no reader of the
    loaded ``Config`` learns that the flat shape ever existed. Nothing else
    reads ``data["whatsapp"]``.

    There is deliberately **no deprecation warning yet**. ``load_config`` runs in
    every host-side skill CLI the proxy spawns per call, so a per-process line is
    a per-call line there; and until the two generators emit the nested shape the
    warning would be about istota's own output, with nothing an operator could
    do. ``config/config.example.toml`` carries the deprecation instead.
    """
    block = data.get("whatsapp")
    if not isinstance(block, dict):
        return

    nested = block.get("cloud")
    if nested is None:
        nested = {}
    elif not isinstance(nested, dict):
        # A `cloud` that is not a table is an operator mistake, and the walk
        # already has the right words for it ("[whatsapp.cloud] must be a
        # table"). Overwriting it here would take the value away and report
        # nothing, so nothing is migrated on top of it and the flat keys are
        # left to the unknown-key report beside that warning.
        return

    for name in _LEGACY_FLAT_WHATSAPP_KEYS:
        if name in block:
            nested.setdefault(name, block.pop(name))

    if nested:
        block["cloud"] = nested
    if "provider" not in block and any(
        _is_whatsapp_cloud_signal(nested.get(name))
        for name in _WHATSAPP_CLOUD_SIGNAL_KEYS
    ):
        block["provider"] = "whatsapp_cloud"


def legacy_spellings(path: tuple[str, ...]) -> list[tuple[str, ...]]:
    """The older paths :func:`normalize_legacy_document` reads as ``path``.

    A writer removing ``path`` removes these too, or the loader would read the
    old spelling back into it.
    """
    path = tuple(path)
    if (
        len(path) == 3 and path[:2] == ("whatsapp", "cloud")
        and path[2] in _LEGACY_FLAT_WHATSAPP_KEYS
    ):
        return [("whatsapp", path[2])]
    if path == ("workspace_mount_path",):
        return [("nextcloud_mount_path",)]
    return [old for old, new in _MOVED_KEYS.items() if new == path]


def fold_section_private_hosts(data: dict) -> list[dict]:
    """Move each ``[<consumer>] private_hosts`` into ``data["private_hosts"]``.

    A union with what the table already says, never "new spelling wins" as in
    `_migrate_moved_keys`, because the failure to avoid is a dropped grant.
    Mutates ``data``, logs nothing and returns what it found as
    ``{kind, path, message}`` entries, so a caller that only wants the moved
    document (the editor) can say nothing about it.

    No message names a host from an old key. An old key is ``warning``, never
    ``retired``: the editor offers to unset a retired key, which would drop the
    grant. A bad value becomes ``discarded``, and grants nothing.
    """
    found: list[dict] = []

    def problem(kind: str, path: tuple[str, ...], message: str) -> None:
        found.append({"kind": kind, "path": path, "message": message})

    # Replaced rather than left in place, so old keys beside it still load. It
    # names no consumer, and a shared list is what this table refuses.
    if "private_hosts" in data and not isinstance(data["private_hosts"], dict):
        data["private_hosts"] = {}
        problem(
            "discarded", ("private_hosts",),
            "private_hosts must be a table of hosts, each listing its consumers, "
            'as in "<host>" = ["browser"]; a list names no consumer, so it is ignored',
        )

    for consumer in PRIVATE_HOST_CONSUMERS:
        section = data.get(consumer)
        if not isinstance(section, dict) or "private_hosts" not in section:
            continue
        entries = section.pop("private_hosts")
        if not isinstance(entries, list):
            problem(
                "discarded", (consumer, "private_hosts"),
                f"[{consumer}] private_hosts must be a list of host names; it grants nothing",
            )
            continue
        if not entries:
            continue
        problem(
            "warning", (consumer, "private_hosts"),
            f"[{consumer}] private_hosts moved to [private_hosts], where each host "
            f'lists its consumers, as in "<host>" = ["{consumer}"]. The old place '
            "still works; move the entries.",
        )
        for index, host in enumerate(entries):
            # A dict or a list must never reach a dict key: that raises in the loader.
            if not isinstance(host, str):
                problem(
                    "discarded", (consumer, "private_hosts", str(index)),
                    f"[{consumer}] private_hosts entry {index} is not a string; it grants nothing",
                )
                continue
            table = data.setdefault("private_hosts", {})
            consumers = table.get(host, [])
            if not isinstance(consumers, list):
                # The old grant wins over a value that granted nothing.
                consumers = []
                problem(
                    "discarded", ("private_hosts", host),
                    f"[private_hosts] {host!r} must be a list of consumers; replaced "
                    f"by the grant in [{consumer}] private_hosts",
                )
            if consumer not in consumers:
                consumers.append(consumer)
            table[host] = consumers
    return found


def normalize_legacy_document(data: dict) -> None:
    """Every rewrite :func:`load_config` applies before the dataclass walk.

    One named step rather than a call buried in the loader, so a second caller
    driving ``apply_section`` itself applies the same rewrites rather than
    reading a rewritten key as one nothing consumes.

    Mutates ``data`` in place, like the walk it feeds. A caller that needs the
    document afterwards copies it first.
    """
    _migrate_whatsapp_flat(data)
    _migrate_web_login_link_ttl(data)
    _migrate_workspace_mount_path(data)
    _migrate_moved_keys(data)
    for problem in fold_section_private_hosts(data):
        report_problem(problem["kind"], problem["path"], problem["message"])


def _migrate_workspace_mount_path(data: dict) -> None:
    """Read ``nextcloud_mount_path`` as ``workspace_mount_path``.

    The key was renamed when a second kind of mount (a host folder shared into
    a VM) began producing it. Both spellings with different values is a load
    error rather than a precedence rule: one of them is a mistake, and either
    answer would point the liveness check and the backup guard at a path the
    operator did not mean.
    """
    if "nextcloud_mount_path" not in data:
        return
    legacy = data.pop("nextcloud_mount_path")
    if "workspace_mount_path" not in data:
        data["workspace_mount_path"] = legacy
        # "warning", not "retired": the editor offers to unset a retired key,
        # and dropping the only mount path changes the storage mode.
        report_problem(
            "warning", ("nextcloud_mount_path",),
            "nextcloud_mount_path was renamed to workspace_mount_path. The old "
            "name still works; rename the key."
        )
        return
    current = data["workspace_mount_path"]
    if isinstance(legacy, str) and isinstance(current, str):
        same = Path(legacy) == Path(current)
    else:
        same = legacy == current
    if not same:
        raise ValueError(
            "config sets both workspace_mount_path and its old name "
            "nextcloud_mount_path, to different paths; keep workspace_mount_path "
            "and remove nextcloud_mount_path"
        )
    report_problem(
        "retired", ("nextcloud_mount_path",),
        "nextcloud_mount_path was renamed to workspace_mount_path and both are "
        "set; remove nextcloud_mount_path."
    )


_MOVED_KEYS: dict[tuple[str, ...], tuple[str, ...]] = {
    ("advisor_model",): ("brain", "claude_code", "advisor_model"),
    ("custom_system_prompt",): ("brain", "custom_system_prompt"),
    ("briefing_shared_blocks",): ("briefings", "shared_blocks"),
}
"""Top-level keys that moved into the section that reads them, old to new."""


def _migrate_moved_keys(data: dict) -> None:
    """Read each of :data:`_MOVED_KEYS` at its new path.

    The new spelling wins when both are set. A target whose parent is not a
    table is left alone, so the walk reports the old key as unknown beside the
    section's own complaint rather than this step overwriting either.
    """
    for old, new in _MOVED_KEYS.items():
        if old[0] not in data:
            continue
        parent = data
        for segment in new[:-1]:
            parent = parent.setdefault(segment, {}) if isinstance(parent, dict) else None
        if not isinstance(parent, dict):
            continue
        dotted = ".".join(new[:-1])
        value = data.pop(old[0])
        if new[-1] in parent:
            report_problem(
                "retired", old,
                "%s moved to [%s] %s and both are set; remove the top-level key.",
                old[0], dotted, new[-1],
            )
            continue
        parent[new[-1]] = value
        # "warning", not "retired": the editor offers to unset a retired key,
        # which here would drop the setting.
        report_problem(
            "warning", old,
            "%s moved to [%s] %s. The old place still works; move the key.",
            old[0], dotted, new[-1],
        )


def _migrate_web_login_link_ttl(data: dict) -> None:
    """Read the retired ``auth_login_link_ttl_minutes`` as the sign-in code TTL.

    Emailed sign-in links became codes (ISSUE-574), and the lifetime setting
    carries over rather than reverting to the default for a deployment that
    tuned it. The new key wins when both are present.
    """
    web = data.get("web")
    if not isinstance(web, dict) or "auth_login_link_ttl_minutes" not in web:
        return
    legacy = web.pop("auth_login_link_ttl_minutes")
    if "auth_sign_in_code_ttl_minutes" not in web:
        web["auth_sign_in_code_ttl_minutes"] = legacy
    report_problem(
        "retired", ("web", "auth_login_link_ttl_minutes"),
        "[web] auth_login_link_ttl_minutes is retired; rename it to "
        "auth_sign_in_code_ttl_minutes (sign-in links are now emailed codes)"
    )


_LEGACY_BRAIN_DEFAULT_TARGETS = ("claude_code",)
"""The blocks the retired top-level ``model`` / ``effort`` migrate onto.

``native`` is deliberately absent. That is the whole defect: the top-level value
is written in the Anthropic vocabulary and cannot carry to an
``openai_compat`` endpoint, so migrating it there would re-create ISSUE-418
inside the fix.
"""


RETIRED_TMUX_KIND = "tmux_claude"
"""The tmux brain's kind. It ran the same `claude` binary on the same
credential as ``claude_code``, so a config naming it loads as ``claude_code``."""


def _retire_tmux_brain(data: dict, config: "Config") -> None:
    """Load a config written for the retired tmux brain onto ``claude_code``.

    A ``tmux_claude`` left in ``kind`` would stop the daemon at ``make_brain``,
    so every place a kind is named moves to ``claude_code`` with a ``retired``
    warning: ``kind``, ``fallback``, the ``source_type_overrides`` values and
    ``room_selectable``. ``[brain.tmux]`` is ignored, except that its ``model``
    and ``effort`` fill an unset ``[brain.claude_code]`` one when the
    deployment ran on tmux, since that is the model it was running. A room,
    job or task row that still names the kind falls through as any unknown pin
    does (``brain.resolve_brain_kind``).
    """
    brain = config.brain
    brain_doc = data.get("brain")
    tmux_doc = brain_doc.get("tmux") if isinstance(brain_doc, dict) else None
    if tmux_doc is not None:
        report_problem(
            "retired", ("brain", "tmux"),
            "[brain.tmux] is retired with the tmux brain and ignored; remove it",
        )

    def retired(path: tuple[str, ...]) -> None:
        report_problem(
            "retired", path,
            "[brain] %s names the retired %r brain; it runs as %r. Write %r.",
            ".".join(path[1:]), RETIRED_TMUX_KIND, "claude_code", "claude_code",
        )

    if (brain.kind or "").strip() == RETIRED_TMUX_KIND:
        brain.kind = "claude_code"
        retired(("brain", "kind"))
        if isinstance(tmux_doc, dict):
            for key in ("model", "effort"):
                value = tmux_doc.get(key)
                if isinstance(value, str) and value.strip() and not getattr(brain.claude_code, key):
                    setattr(brain.claude_code, key, value.strip())
    if (brain.fallback or "").strip() == RETIRED_TMUX_KIND:
        brain.fallback = "claude_code"
        retired(("brain", "fallback"))
    for source_type, target in list((brain.source_type_overrides or {}).items()):
        if str(target).strip() == RETIRED_TMUX_KIND:
            brain.source_type_overrides[source_type] = "claude_code"
            retired(("brain", "source_type_overrides", source_type))
    if RETIRED_TMUX_KIND in (brain.room_selectable or []):
        kept: list[str] = []
        for name in brain.room_selectable:
            name = "claude_code" if name == RETIRED_TMUX_KIND else name
            if name not in kept:
                kept.append(name)
        brain.room_selectable = kept
        retired(("brain", "room_selectable"))


def _apply_legacy_brain_defaults(data: dict, config: "Config") -> None:
    """Migrate the retired top-level ``model`` / ``effort`` onto the CLI brains.

    Runs after the walk, so a block that sets its own value keeps it — the new
    spelling always wins, and only an unset field is filled. Warns whenever the
    old key is present at all, because the file is rewritten by Ansible on every
    deploy but not on the Docker or hand-written shapes, so an unwarned config
    carries the old name for years.

    Keyed on the key's **presence in the file**, not on its resolved value: the
    dataclass default and an explicit ``model = ""`` are the same value, so
    presence is the only way to tell an operator who wrote the retired key from
    one who has already migrated. An explicitly empty key therefore warns too,
    which is right — it is still the retired spelling sitting in the file. The
    *value* comes off ``config``, so it has been through the walk's own type
    coercion.
    """
    for old in ("model", "effort"):
        if old not in data:
            continue
        value = getattr(config, old, "")
        targets = [
            name for name in _LEGACY_BRAIN_DEFAULT_TARGETS
            if not getattr(getattr(config.brain, name, None), old, "")
        ]
        report_problem(
            "retired", (old,),
            "[config] top-level `%s` is deprecated: it is the claude_code "
            "brain's default, not a deployment-wide one, and setting it here "
            "shadowed every other brain's own (ISSUE-418). Move it to "
            "[brain.claude_code] %s.", old, old,
        )
        if not value:
            continue
        for name in targets:
            block = getattr(config.brain, name, None)
            if block is not None:
                setattr(block, old, value)
    _warn_native_lost_its_only_model(data, config)


def _warn_native_lost_its_only_model(data: dict, config: "Config") -> None:
    """Name the one upgrade this change can leave with no model at all.

    A deployment that runs the native brain and set its model *only* at the top
    level used to work, because the executor substituted that value into every
    request — which is exactly the ISSUE-418 defect, an Anthropic id on an
    ``openai_compat`` endpoint, but it did resolve to something. The migration
    deliberately refuses to carry that value onto ``[brain.native]``, so such a
    deployment now sends an empty model, which most endpoints reject outright.

    Silence would be the worst outcome here: the failure is at the provider, per
    task, and names nothing an operator could connect to an upgrade. So this
    says it once at load, naming the key to set. It cannot be a refusal — a
    config that fails to load takes the whole daemon down, and this is a
    deployment that may also reach native only as a fallback, where the primary
    is fine.

    Reachability is asked the way ``_validate_brain_fallback`` asks it: kind,
    fallback, or any ``source_type_overrides`` target. A deployment that cannot
    reach native has nothing to warn about.
    """
    if "model" not in data or not getattr(config, "model", ""):
        return
    if getattr(config.brain.native, "model", ""):
        return
    targets = {config.brain.kind, config.brain.fallback}
    targets |= set((config.brain.source_type_overrides or {}).values())
    if "native" not in targets:
        return
    report_problem(
        "warning", ("brain", "native", "model"),
        "[config] the native brain is reachable but [brain.native] model is "
        "empty, and the top-level `model` is no longer applied to it "
        "(ISSUE-418) — an Anthropic model id cannot carry to an openai_compat "
        "endpoint. Native tasks will send an empty model, which most endpoints "
        "reject. Set [brain.native] model.",
    )


def _advisor_model(raw: object, key: str) -> object:
    """The advisor model name, which must be a string or nothing.

    Keeps its own message rather than taking the generic one: this field is
    resolved through the alias table like `model`, and an operator who wrote a
    table here has made a different mistake from one who wrote a number.
    """
    if isinstance(raw, str):
        return raw
    report_problem(
        "discarded", key_path(key),
        "advisor_model must be a string, got %s; ignoring", type(raw).__name__,
    )
    return _KEEP


def _wallet_authorization_minutes(raw, key):
    try:
        if isinstance(raw, bool):
            raise ValueError
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        report_problem("discarded", key_path(key), "%s must be an integer; keeping the default", key)
        return _KEEP
    return max(5, min(240, value))


def _non_negative_int(raw: object, key: str) -> object:
    """A count where zero is meaningful and a negative value is a typo."""
    value = coerce_int(raw, key)
    if value is _KEEP:
        return _KEEP
    if value < 0:
        report_problem(
            "discarded", key_path(key),
            "[config] %s=%s must be >= 0; keeping the default", key, Value(raw),
        )
        return _KEEP
    return value


def _thread_grant_idle_days(raw: object, key: str) -> object:
    """``[email] thread_grant_idle_days``, where a negative value fails the load.

    Not discarded with the default kept, as other counts are: a grant lets
    mail out unasked, and an operator who typed ``-1`` meant something other
    than 30 days, so the process stops rather than picking for them.
    """
    value = coerce_int(raw, key)
    if value is _KEEP:
        return _KEEP
    if value < 0:
        raise ValueError(
            f"[email] thread_grant_idle_days={value} is not valid. Use 0 for "
            "grants that never lapse, or a number of days."
        )
    return value


#: `[email.alias] local_part_length`. Under 8 an alias can be guessed, and 64 is
#: the longest local part an address may have (RFC 5321).
ALIAS_LOCAL_PART_LENGTH_RANGE = (8, 64)


def _alias_local_part_length(raw: object, key: str) -> object:
    """Kept at the default rather than clamped to 8: the default is the safe length."""
    value = coerce_int(raw, key)
    if value is _KEEP:
        return _KEEP
    low, high = ALIAS_LOCAL_PART_LENGTH_RANGE
    if not low <= value <= high:
        report_problem(
            "discarded", key_path(key),
            "[config] %s=%s is outside %d..%d; keeping the default", key, Value(raw), low, high,
        )
        return _KEEP
    return value


def _alias_recipient_headers(raw: object, key: str) -> object:
    """Header names, each once whatever its case; the default list when none is left."""
    entries = coerce_str_list(raw, key)
    if entries is _KEEP:
        return _KEEP
    names: list[str] = []
    for entry in entries:
        name = entry.strip()
        # RFC 5322 field names: printable ASCII without the colon.
        if not re.fullmatch(r"[!-9;-~]+", name):
            report_problem(
                "discarded", key_path(key),
                "[config] %s entry %s is not a header name; ignoring it", key, Value(entry),
            )
        elif name.lower() not in {known.lower() for known in names}:
            names.append(name)
    if not names:
        report_problem(
            "discarded", key_path(key), "[config] %s names no header; keeping the default", key,
        )
        return _KEEP
    return names


def _alias_reserved_local_parts(raw: object, key: str) -> object:
    entries = coerce_str_list(raw, key)
    if entries is _KEEP:
        return _KEEP
    names: list[str] = []
    for entry in entries:
        name = entry.strip().lower()
        if not re.fullmatch(r"[^\s@]+", name):
            report_problem(
                "discarded", key_path(key),
                "[config] %s entry %s is not the part of an address before the @; ignoring it",
                key, Value(entry),
            )
        elif name not in names:
            names.append(name)
    return names


def _shared_address(raw: object, key: str) -> object:
    """``[email] shared_address``: an unquoted local part with no plus tag, lowercased."""
    name = raw.strip().lower() if isinstance(raw, str) else None
    if name is None or (name and not re.fullmatch(
        r"(?=.{1,64}\Z)[\w!#$%&'*/=?^`{|}~-]+(?:\.[\w!#$%&'*/=?^`{|}~-]+)*", name, re.ASCII,
    )):
        report_problem(
            "discarded", key_path(key),
            '[config] %s=%s must be the part of an address before the @, such as "shared", '
            "with no plus sign; there is no shared address", key, Value(raw),
        )
        return ""
    return name


def _known_mail_provider(raw: object, key: str) -> object:
    """``[email] provider``, kept as written when this release has no such entry:
    it is only shown, and an older release may read a newer one's config."""
    if not isinstance(raw, str):
        report_problem("discarded", key_path(key), "[config] %s=%s must be a string; ignoring it", key, Value(raw))
        return _KEEP
    if raw not in MAIL_PROVIDER_IDS:
        report_problem(
            "warning", key_path(key),
            "[config] %s=%s is not in this release's provider list, so its setup steps are not shown. "
            "Mail works as before", key, Value(raw),
        )
    return raw


def _settle_catchall(data: dict, config: Config) -> None:
    """The catch-all settings that depend on another ``[email]`` key.

    Replaced and never raised, since every process loads the config: the
    admin page that would correct the value has to come up on it.
    """
    email = config.email
    if email.catchall_domain and not (email.enabled and email.bot_domain):
        email.catchall_domain = False
        report_problem(
            "discarded", ("email", "catchall_domain"),
            "[email] catchall_domain needs [email] enabled and a bot_email with a domain; "
            "reading it as false",
        )
    if email.send_as != "off" and not email.catchall_domain:
        email.send_as = "off"
        report_problem(
            "warning", ("email", "send_as"),
            "[email] send_as needs catchall_domain; reading it as off",
        )
    if email.bot_local_part not in email.alias.reserved_local_parts:
        return
    email.alias.reserved_local_parts = [
        name for name in email.alias.reserved_local_parts if name != email.bot_local_part
    ]
    table = data.get("email")
    alias = table.get("alias") if isinstance(table, dict) else None
    # The default list holds names a bot may have, and nobody wrote that.
    if isinstance(alias, dict) and "reserved_local_parts" in alias:
        report_problem(
            "discarded", ("email", "alias", "reserved_local_parts"),
            "[email.alias] reserved_local_parts holds %r, the bot's own address; ignoring it",
            email.bot_local_part,
        )


def _drop_shared_address(config: Config, why: str) -> None:
    report_problem(
        "discarded", ("email", "shared_address"),
        "[email] shared_address=%s %s; there is no shared address", config.email.shared_address, why,
    )
    config.email.shared_address = ""


def _settle_shared_address(config: Config) -> None:
    """Drop a shared address the rest of ``[email]`` has no place for."""
    email = config.email
    if not email.shared_address:
        return
    if not (email.enabled and email.bot_domain):
        _drop_shared_address(config, "needs [email] enabled and a bot_email with a domain")
    elif email.shared_address == email.bot_local_part:
        _drop_shared_address(config, "is the bot's own address")
    elif email.shared_address in email.alias.reserved_local_parts:
        _drop_shared_address(config, "is in [email.alias] reserved_local_parts")
    elif "+" in email.bot_local_part and not email.catchall_domain:
        _drop_shared_address(config, "needs a bot_email with no plus sign")


def _drop_taken_shared_address(config: Config, *, read_db: bool) -> None:
    """Drop a shared address that is a user's ID or an alias: what is sent
    there is one person's. A database that cannot answer drops nothing, since
    an alias comes first wherever mail is placed."""
    from .mail.aliases import is_alias_local_part  # avoid an import cycle at module load

    name = config.email.shared_address
    if not name:
        return
    if any(user_id.lower() == name for user_id in config.users):
        _drop_shared_address(config, "is a user's ID")
    elif read_db and is_alias_local_part(config.db_path, name, config.email.bot_domain):
        _drop_shared_address(config, "is an alias of a user's")


FX_SOURCES = ("NBP", "ECB")


def _fx_sources(raw: object, key: str) -> object:
    """``[money] fx_sources``: known sources, upper-cased, each once.

    An unknown name is dropped as a `discarded` problem rather than kept, since
    it would match no source and fetch nothing without saying why.
    """
    if not isinstance(raw, list):
        report_problem(
            "discarded", key_path(key),
            "[config] %s must be a list of source names; keeping the default", key,
        )
        return _KEEP
    sources: list[str] = []
    for entry in raw:
        name = entry.strip().upper() if isinstance(entry, str) else entry
        if name not in FX_SOURCES:
            report_problem(
                "discarded", key_path(key),
                "[config] %s entry %s is not a known source (expected %s); ignoring it",
                key, Value(entry), " or ".join(repr(v) for v in FX_SOURCES),
            )
            continue
        if name not in sources:
            sources.append(name)
    return sources


def _only_boolean(raw: object, key: str, *, otherwise: bool = False) -> object:
    """A real TOML boolean; anything else, a quoted one included, reads as ``otherwise``."""
    if isinstance(raw, bool):
        return raw
    report_problem(
        "discarded", key_path(key),
        "[config] %s=%s must be true or false, without quotes; using %s",
        key, Value(raw), str(otherwise).lower(),
    )
    return otherwise


def _i18n_languages(raw: object, key: str) -> object:
    """``[i18n] languages``, each entry normalized; one Babel cannot parse fails the load.

    Failing rather than dropping the entry, as `_thread_grant_idle_days` does:
    a dropped language reads as English for every user who chose it, with
    nothing to say why. The error names the entry's position so it can be found.
    """
    from istota.i18n.languages import normalize

    if not isinstance(raw, list):
        report_problem(
            "discarded", key_path(key),
            "[config] %s must be a list of language tags; keeping the default", key,
        )
        return _KEEP
    tags: list[str] = []
    for position, entry in enumerate(raw, start=1):
        try:
            tag = normalize(entry)
        except ValueError:
            raise ValueError(
                f"[i18n] languages entry {position} ({entry!r}) is not a language tag. "
                'Use a BCP 47 tag such as "pl" or "pt-BR".'
            ) from None
        if tag and tag not in tags:
            tags.append(tag)
    return tags


def _positive_float(raw: object, key: str) -> object:
    """A number that must be greater than zero to mean anything.

    The generic float coercion already refuses a bool and a non-finite value --
    NaN compares false against every threshold, so it would switch off the
    comparison it feeds rather than failing. This adds the sign, for a ceiling
    where zero or negative would mean the same thing.
    """
    value = coerce_float(raw, key)
    if value is _KEEP:
        return _KEEP
    if value <= 0:
        report_problem(
            "discarded", key_path(key),
            "[config] %s=%s is not a positive number; keeping the default", key, Value(raw),
        )
        return _KEEP
    return value


def _disk_amount(raw: object, key: str) -> object:
    """A percentage of the disk or a size, as `exec_protocol.disk_amount_bytes` reads it."""
    text = str(raw) if isinstance(raw, (str, int)) and not isinstance(raw, bool) else ""
    try:
        disk_amount_bytes(text, 0)
    except ValueError:
        report_problem(
            "discarded", key_path(key),
            '[config] %s=%s is not a percentage such as "25%%" or a size such as "20g"; '
            "keeping the default", key, Value(raw),
        )
        return _KEEP
    return text


def _at_least(minimum: int) -> Hook:
    """A hook for an integer with a floor: below it is raised to it, with a problem.

    Clamped rather than kept at the default, because a value under the floor
    says the operator wants it as low as it goes.
    """
    def hook(raw: object, key: str) -> object:
        value = coerce_int(raw, key)
        if value is _KEEP:
            return _KEEP
        if value < minimum:
            report_problem(
                "discarded", key_path(key),
                "[config] %s=%s is below the minimum; using %d", key, Value(raw), minimum,
            )
            return minimum
        return value

    return hook


def _float_at_least(minimum: float) -> Hook:
    """`_at_least` for a number that may be fractional: below the floor is raised to it."""
    def hook(raw: object, key: str) -> object:
        value = coerce_float(raw, key)
        if value is _KEEP:
            return _KEEP
        if value < minimum:
            report_problem(
                "discarded", key_path(key),
                "[config] %s=%s is below the minimum; using %s", key, Value(raw), minimum,
            )
            return minimum
        return value

    return hook


def _between(minimum: int, maximum: int) -> Hook:
    """A hook for an integer with both bounds, clamped with a problem as `_at_least` is."""
    def hook(raw: object, key: str) -> object:
        value = coerce_int(raw, key)
        if value is _KEEP:
            return _KEEP
        clamped = max(minimum, min(maximum, value))
        if clamped != value:
            report_problem(
                "discarded", key_path(key),
                "[config] %s=%s is outside %d..%d; using %d",
                key, Value(raw), minimum, maximum, clamped,
            )
        return clamped

    return hook


def _positive_int(raw: object, key: str) -> object:
    """A duration or count where zero is not a smaller value but a different mode.

    ``_non_negative_int`` beside this one exists for the settings where ``0``
    means *unlimited*; this is for the ones where it means *broken*.
    """
    value = coerce_int(raw, key)
    if value is _KEEP:
        return _KEEP
    if value <= 0:
        report_problem(
            "discarded", key_path(key),
            "[config] %s=%s must be greater than 0; keeping the default", key, Value(raw),
        )
        return _KEEP
    return value


#: `[developer.review]` keys from the two-reviewer design, which no field reads.
_RETIRED_REVIEW_KEYS = (
    "conformance_model",
    "bughunt_model",
    "both_agents_threshold_lines",
    "boundary_patterns",
    "max_context_chars",
    "max_file_chars",
    "max_callers_per_symbol",
    "max_need_files",
)


def _review_section(raw: object, key: str) -> object:
    """`[developer.review]`, with the two-reviewer keys migrated or dropped.

    `bughunt_model` was the correctness reviewer's model, which is what the one
    reviewer now is, so it stands in for an absent `model`. Every retired key
    is then dropped before the walk with one INFO line: an upgraded deployment
    did nothing wrong by still having them, and the unknown-key warning would
    say otherwise on every boot. The rest of the section is walked as usual,
    its own hooks included.
    """
    if not isinstance(raw, dict):
        return _warn(key, raw, "a table")
    data = dict(raw)
    if "model" not in data and "bughunt_model" in data:
        data["model"] = data["bughunt_model"]
        logger.info(
            "[config] [%s] bughunt_model is now model; using its value", key,
        )
    retired = [name for name in _RETIRED_REVIEW_KEYS if name in data]
    for name in retired:
        del data[name]
    if retired:
        logger.info(
            "[config] [%s] ignoring settings retired with the second reviewer: %s",
            key, ", ".join(retired),
        )
    for name in retired:
        report_problem(
            "retired", (*key_path(key), name),
            "[config] [%s] %s was retired with the second reviewer and is ignored",
            key, name, log=False,
        )
    review = ReviewConfig()
    unknown: list[str] = []
    apply_section(review, data, prefix=key, hooks=_CONFIG_HOOKS, unknown=unknown)
    report_unknown(unknown)
    return review


def _servarr_apps(raw: object, key: str) -> object:
    """`[servarr.apps.<app>]` tables as `ServarrApp` instances.

    The generic walk passes a dict field through as raw dicts, so without this
    `apps["radarr"]` would be a plain dict and the key would show in its repr.
    A missing `url` or `api_key` is mapped to "" here and judged by
    `_settle_servarr_apps`, after the environment is read, since the key
    normally arrives from a stack secrets file. Unknown app names are kept
    here and warned about by `_validate_servarr`, which owns that judgement.
    """
    if not isinstance(raw, dict):
        # No value in the message: an `[[servarr.apps]]` array carries api_keys.
        report_problem(
            "discarded", key_path(key),
            "[config] %s must be a table of [servarr.apps.<app>] tables; ignoring it",
            key,
        )
        return {}
    apps: dict[str, ServarrApp] = {}
    for name, table in raw.items():
        path = (*key_path(key), str(name))
        if not isinstance(table, dict):
            report_problem(
                "discarded", path,
                "[config] [servarr.apps.%s] must be a table with a url; ignoring it",
                name,
            )
            continue
        for extra in sorted(set(table) - {"url", "api_key"}):
            report_problem(
                "unknown", (*path, str(extra)),
                "[config] servarr.apps.%s.%s is not a recognised key and is ignored",
                name, extra,
            )
        url = table.get("url")
        api_key = table.get("api_key")
        apps[str(name)] = ServarrApp(
            url=url.strip() if isinstance(url, str) else "",
            api_key=api_key.strip() if isinstance(api_key, str) else "",
        )
    return apps


def parse_native_extra_headers(raw: str) -> dict[str, str] | None:
    """`ISTOTA_BRAIN_NATIVE_EXTRA_HEADERS` as the headers it carries, or None
    when it is not a JSON object of header name to string value."""
    try:
        headers = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(headers, dict) or not all(
        isinstance(name, str) and isinstance(value, str) for name, value in headers.items()
    ):
        return None
    return headers


_PROVIDER_TABLE_KEYS = frozenset(f.name for f in dataclasses.fields(ProviderConfig))


def _provider_bool(raw: object, path: tuple[str, ...]) -> object:
    if isinstance(raw, bool):
        return raw
    report_problem("discarded", path, "[config] %s must be true or false; ignoring it", ".".join(path))
    return _KEEP


def _provider_choice(raw: object, path: tuple[str, ...], valid: tuple[str, ...]) -> object:
    if isinstance(raw, str) and raw in valid:
        return raw
    report_problem(
        "discarded", path, "[config] %s=%s is not one of %s; ignoring it",
        ".".join(path), Value(raw), "/".join(valid),
    )
    return _KEEP


def _provider_table(provider_id: str, table: dict, base: ProviderConfig) -> ProviderConfig | None:
    """`base` with the fields `table` sets, or `None` when the table is refused.

    A refusal is a `discarded` problem: the provider is left out and the rest of
    the config loads.
    """
    path = ("providers", provider_id)
    provider = dataclasses.replace(
        base,
        extra_headers=dict(base.extra_headers),
        compat=dict(base.compat),
        models=list(base.models),
    )
    for extra in sorted(set(table) - _PROVIDER_TABLE_KEYS):
        report_problem(
            "unknown", (*path, str(extra)),
            "[config] providers.%s.%s is not a recognised key and is ignored", provider_id, extra,
        )
    for name in ("kind", "base_url", "api_key", "default_model"):
        if name in table:
            raw = table[name]
            if isinstance(raw, str):
                setattr(provider, name, raw.strip())
            else:
                report_problem(
                    "discarded", (*path, name), "[config] providers.%s.%s must be a string; ignoring it",
                    provider_id, name,
                )
    if "extra_headers" in table:
        raw = table["extra_headers"]
        if isinstance(raw, dict) and all(isinstance(v, str) for v in raw.values()):
            provider.extra_headers = {str(k): v for k, v in raw.items()}
        else:
            report_problem(
                "discarded", (*path, "extra_headers"),
                "[config] providers.%s.extra_headers must be a table of header names to "
                "strings; ignoring it", provider_id,
            )
    for name in ("prompt_caching", "prompt_cache_key", "discover"):
        if name in table:
            value = _provider_bool(table[name], (*path, name))
            if value is not _KEEP:
                setattr(provider, name, value)
    for name, valid in (
        ("prompt_cache_ttl", PROMPT_CACHE_TTLS),
        ("strict_tool_schemas", STRICT_TOOL_SCHEMA_MODES),
        ("reasoning_replay", REASONING_REPLAY_MODES),
    ):
        if name in table:
            value = _provider_choice(table[name], (*path, name), valid)
            if value is not _KEEP:
                setattr(provider, name, value)
    if "discover_ttl_hours" in table:
        value = coerce_float(table["discover_ttl_hours"], f"providers.{provider_id}.discover_ttl_hours")
        if value is not _KEEP:
            provider.discover_ttl_hours = value
    if "compat" in table:
        raw = table["compat"]
        if not isinstance(raw, dict):
            report_problem(
                "discarded", (*path, "compat"), "[config] providers.%s.compat must be a table; ignoring it",
                provider_id,
            )
        else:
            for key, value in raw.items():
                if key not in COMPAT_TABLE_KEYS:
                    report_problem(
                        "unknown", (*path, "compat", str(key)),
                        "[config] providers.%s.compat.%s is not a recognised key and is ignored",
                        provider_id, key,
                    )
                    continue
                checked = _provider_bool(value, (*path, "compat", str(key)))
                if checked is not _KEEP:
                    provider.compat[str(key)] = checked
    if "models" in table:
        raw = table["models"]
        if not isinstance(raw, list) or not all(
            isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"].strip() for m in raw
        ):
            report_problem(
                "discarded", (*path, "models"),
                "[config] providers.%s.models must be a list of tables, each with an id; "
                "ignoring the provider", provider_id,
            )
            return None
        provider.models = [dict(m) for m in raw]

    if provider.kind not in PROVIDER_KINDS:
        report_problem(
            "discarded", (*path, "kind"),
            "[config] providers.%s needs kind = one of %s; ignoring the provider",
            provider_id, "/".join(PROVIDER_KINDS),
        )
        return None
    try:
        parts = urlsplit(provider.base_url) if provider.base_url else None
        host = parts.hostname if parts is not None else None
    except ValueError:
        parts, host = None, None
    if parts is None or parts.scheme not in ("http", "https") or not host:
        report_problem(
            "discarded", (*path, "base_url"),
            "[config] providers.%s needs an http(s) base_url; ignoring the provider", provider_id,
        )
        return None
    return provider


def _providers(raw: object, key: str) -> object:
    """`[providers.<id>]` tables over the built-ins, as `ProviderConfig` records.

    A table with a built-in id sets fields on it and may not change its kind.
    Any other id must be a valid provider id and set `kind` and `base_url`. A
    refused table is a `discarded` problem and leaves that provider out (a
    built-in keeps its defaults); the rest of the config loads.
    """
    providers = builtin_provider_configs()
    if not isinstance(raw, dict):
        report_problem(
            "discarded", key_path(key),
            "[config] %s must be a table of [providers.<id>] tables; ignoring it", key,
        )
        return providers
    for provider_id, table in raw.items():
        provider_id = str(provider_id)
        path = ("providers", provider_id)
        if not is_provider_id(provider_id):
            report_problem(
                "discarded", path,
                "[config] [providers.%s]: a provider id is lowercase letters, digits and _, "
                "starting with a letter; ignoring the table", provider_id,
            )
            continue
        if not isinstance(table, dict):
            report_problem(
                "discarded", path, "[config] [providers.%s] must be a table; ignoring it", provider_id,
            )
            continue
        builtin = providers.get(provider_id)
        if builtin is not None:
            kind = table.get("kind")
            if kind is not None and kind != builtin.kind:
                report_problem(
                    "discarded", (*path, "kind"),
                    "[config] [providers.%s] is built in with kind = %r and cannot be another kind; "
                    "ignoring the table", provider_id, builtin.kind,
                )
                continue
            base = builtin
        else:
            base = ProviderConfig()
        provider = _provider_table(provider_id, table, base)
        if provider is not None:
            providers[provider_id] = provider
    return providers


@dataclass(frozen=True)
class LegacyProviderSource:
    """One pre-provider source of native's endpoint or key, and what it is read as."""

    source: str        # `brain.native.<field>` or `env:<VARIABLE>`
    target: str        # the `ProviderConfig` field it fills on the implied provider
    replacement: str   # what to write instead, for doctor and `apply --check`
    # The provider it fills: "" for native's implied provider, else a fixed id.
    provider: str = ""


#: Every legacy source of the native brain's endpoint and key, read for one
#: release as the fields of an implied provider, and nowhere else. The implied
#: provider's id comes from the legacy base URL's host (`implied_provider_id`),
#: or is `[brain.native] provider` when the document names one and no base URL.
#: `ANTHROPIC_API_KEY` (the CLI's key) is the `anthropic` provider's key, and,
#: with no OAuth token and `[brain.claude_code] auth` unset, makes the CLI mode
#: `"api_key"` (`llm.providers.resolve_cli_auth`), which is what such an
#: install meant.
LEGACY_PROVIDER_SOURCES: tuple[LegacyProviderSource, ...] = (
    LegacyProviderSource("brain.native.base_url", "base_url", "[providers.<id>] base_url"),
    LegacyProviderSource("brain.native.api_key", "api_key", "[providers.<id>] api_key"),
    LegacyProviderSource("brain.native.extra_headers", "extra_headers", "[providers.<id>] extra_headers"),
    LegacyProviderSource("brain.native.prompt_caching", "prompt_caching", "[providers.<id>] prompt_caching"),
    LegacyProviderSource("brain.native.prompt_cache_key", "prompt_cache_key", "[providers.<id>] prompt_cache_key"),
    LegacyProviderSource("brain.native.prompt_cache_ttl", "prompt_cache_ttl", "[providers.<id>] prompt_cache_ttl"),
    LegacyProviderSource("brain.native.strict_tool_schemas", "strict_tool_schemas", "[providers.<id>] strict_tool_schemas"),
    LegacyProviderSource("brain.native.reasoning_replay", "reasoning_replay", "[providers.<id>] reasoning_replay"),
    LegacyProviderSource("brain.native.model_catalog_fetch", "discover", "[providers.<id>] discover"),
    LegacyProviderSource("brain.native.model_catalog_cache_ttl_hours", "discover_ttl_hours", "[providers.<id>] discover_ttl_hours"),
    LegacyProviderSource("env:ISTOTA_BRAIN_NATIVE_API_KEY", "api_key", "ISTOTA_PROVIDER_<ID>_API_KEY (the stack secret istota_provider_<id>_api_key)"),
    LegacyProviderSource("env:ISTOTA_BRAIN_NATIVE_EXTRA_HEADERS", "extra_headers", "ISTOTA_PROVIDER_<ID>_EXTRA_HEADERS (the stack secret istota_provider_<id>_extra_headers)"),
    LegacyProviderSource(
        "env:ANTHROPIC_API_KEY", "api_key",
        "ISTOTA_PROVIDER_ANTHROPIC_API_KEY (the stack secret istota_provider_anthropic_api_key) "
        'and [brain.claude_code] auth = "api_key"',
        provider="anthropic",
    ),
)

#: The legacy variable holding the `claude` CLI's API key.
LEGACY_CLI_API_KEY = "ANTHROPIC_API_KEY"

#: `[brain.native] model_overrides` is read under `[models.overrides]` for the
#: same release (`_apply_catalogue_layers`).
LEGACY_MODEL_OVERRIDES = "brain.native.model_overrides"


def _legacy_base_url(kind: str, base_url: str) -> str:
    # An `anthropic` provider's base URL is the API root; the legacy field
    # carried the OpenAI-compatible path.
    if kind == "anthropic":
        trimmed = base_url.rstrip("/")
        return trimmed[: -len("/v1")] if trimmed.endswith("/v1") else trimmed
    return base_url


def legacy_provider_sources_in_use(
    data: object, environ: Mapping[str, str],
) -> list[LegacyProviderSource]:
    """The legacy sources a document and an environment set, in table order."""
    brain = data.get("brain") if isinstance(data, dict) else None
    native = brain.get("native") if isinstance(brain, dict) else None
    native = native if isinstance(native, dict) else {}
    found = []
    for row in LEGACY_PROVIDER_SOURCES:
        if row.source.startswith("env:"):
            if (environ.get(row.source[4:]) or "").strip():
                found.append(row)
        elif row.source.rsplit(".", 1)[1] in native:
            found.append(row)
    return found


def _settle_providers(data: dict, config: Config, environ: Mapping[str, str]) -> None:
    """Fold the legacy native sources into an implied provider, then apply the
    current per-provider variables over every provider.

    Precedence: a `[providers.<id>]` table for the implied id wins over the old
    fields as a whole, and a current variable wins over its legacy one. Each
    legacy source in use is a `warning` problem recorded without logging (D20):
    doctor and `istota apply --check` name it; the load says nothing.
    """
    native = config.brain.native
    provider_setting = (native.provider or "").strip()
    if provider_setting == "openai_compat":
        provider_setting = ""
    native.provider = provider_setting

    all_in_use = legacy_provider_sources_in_use(data, environ)
    for row in all_in_use:
        if row.provider:
            report_problem(
                "warning", ("providers", row.provider, row.target),
                "%s is read for one release as the %s provider's %s; move it to %s",
                row.source.removeprefix("env:"), row.provider, row.target, row.replacement, log=False,
            )
            continue
        path = ("brain", "native") if row.source.startswith("env:") else tuple(row.source.split("."))
        report_problem(
            "warning", path,
            "%s is read for one release as the native provider's %s; move it to %s",
            row.source.removeprefix("env:"), row.target, row.replacement, log=False,
        )
    in_use = [row for row in all_in_use if not row.provider]

    document_providers = data.get("providers") if isinstance(data.get("providers"), dict) else {}
    legacy_fields = {row.target for row in in_use if not row.source.startswith("env:")}
    legacy_base = native.base_url.strip() if "base_url" in legacy_fields else ""
    implied = implied_provider_id(legacy_base) if legacy_base else provider_setting
    cli_legacy_key = (environ.get(LEGACY_CLI_API_KEY) or "").strip()
    native_legacy_key = (
        (native.api_key or "").strip() if "api_key" in legacy_fields else ""
    ) or (environ.get("ISTOTA_BRAIN_NATIVE_API_KEY") or "").strip()
    split_off = (
        implied == "anthropic" and bool(legacy_base)
        and "anthropic" not in document_providers
        and bool(cli_legacy_key) and bool(native_legacy_key)
        and cli_legacy_key != native_legacy_key
        and not (environ.get(provider_key_variable("anthropic")) or "").strip()
    )
    if split_off:
        # Two legacy keys for one endpoint (separate workspaces or billing):
        # each keeps doing what it did, native's on a provider of its own.
        implied = "native"
    if implied and in_use:
        table_wins = implied in document_providers
        provider = config.providers.get(implied)
        if provider is None and legacy_base and not table_wins:
            provider = ProviderConfig(kind="anthropic" if split_off else "openai_compat")
            config.providers[implied] = provider
        if provider is not None and not table_wins:
            if legacy_base:
                provider.base_url = _legacy_base_url(provider.kind, legacy_base)
            for target in sorted(legacy_fields - {"base_url"}):
                if target == "discover":
                    provider.discover = bool(native.model_catalog_fetch)
                elif target == "discover_ttl_hours":
                    provider.discover_ttl_hours = float(native.model_catalog_cache_ttl_hours)
                elif target == "extra_headers":
                    provider.extra_headers = dict(native.extra_headers or {})
                else:
                    setattr(provider, target, getattr(native, target))
        if provider is not None:
            # A legacy variable fills in only where no current source has: not
            # over the current variable, and not over a current table's value.
            legacy_key = (environ.get("ISTOTA_BRAIN_NATIVE_API_KEY") or "").strip()
            if (
                legacy_key
                and not (environ.get(provider_key_variable(implied)) or "").strip()
                and not (table_wins and provider.api_key)
            ):
                provider.api_key = legacy_key
            raw_headers = environ.get("ISTOTA_BRAIN_NATIVE_EXTRA_HEADERS") or ""
            if (
                raw_headers
                and not environ.get(provider_headers_variable(implied))
                and not (table_wins and provider.extra_headers)
            ):
                headers = parse_native_extra_headers(raw_headers)
                if headers is None:
                    report_problem(
                        "discarded", ("brain", "native", "extra_headers"),
                        "ISTOTA_BRAIN_NATIVE_EXTRA_HEADERS is not a JSON object of header names "
                        "to string values; keeping the provider's extra_headers",
                    )
                else:
                    provider.extra_headers = headers
        if not native.provider and provider is not None:
            native.provider = implied

    # The CLI's legacy key, as the `anthropic` provider's when nothing current
    # holds one.
    anthropic = config.providers.get("anthropic")
    if (
        cli_legacy_key and anthropic is not None and not anthropic.api_key
        and not (environ.get(provider_key_variable("anthropic")) or "").strip()
    ):
        anthropic.api_key = cli_legacy_key

    for provider_id, provider in config.providers.items():
        key = (environ.get(provider_key_variable(provider_id)) or "").strip()
        if key:
            provider.api_key = key
        raw = environ.get(provider_headers_variable(provider_id)) or ""
        if raw:
            headers = parse_native_extra_headers(raw)
            if headers is None:
                report_problem(
                    "discarded", ("providers", provider_id, "extra_headers"),
                    "%s is not a JSON object of header names to string values; keeping "
                    "[providers.%s] extra_headers from the config file",
                    provider_headers_variable(provider_id), provider_id,
                )
            else:
                provider.extra_headers = headers


#: `[brain.native]` fields a directly-built `NativeBrainConfig` may carry as
#: legacy sources: every `LEGACY_PROVIDER_SOURCES` row read from the document.
_LEGACY_NATIVE_FIELDS = tuple(
    row.source.rsplit(".", 1)[1] for row in LEGACY_PROVIDER_SOURCES
    if not row.source.startswith("env:")
)


def providers_for_native(native: "NativeBrainConfig") -> tuple[dict, str]:
    """The provider specs and native's provider id, for a `NativeBrainConfig`
    that never went through `load_config`.

    Its non-default legacy fields stand in for the document, read through the
    same transition table; no environment is read.
    """
    from .llm.providers import build_providers

    default = NativeBrainConfig()
    native_doc = {
        name: getattr(native, name) for name in _LEGACY_NATIVE_FIELDS
        if getattr(native, name) != getattr(default, name)
    }
    config = Config()
    config.brain.native = dataclasses.replace(native)
    _settle_providers({"brain": {"native": native_doc}}, config, {})
    return build_providers(config), config.brain.native.provider


def _models_enabled(raw) -> list[str] | None:  # noqa: ANN001
    """``[models] enabled`` as a list of non-empty pattern strings.

    Not a list keeps the default (``None``); an entry that is not a non-empty
    string is dropped. Each refusal is a ``discarded`` problem. Whether a
    pattern matches anything is doctor's question (D20), not the loader's.
    """
    if not isinstance(raw, list):
        report_problem(
            "discarded", ("models", "enabled"),
            "[config] models.enabled must be a list of patterns, got %s; keeping the default",
            type(raw).__name__,
        )
        return None
    patterns: list[str] = []
    for index, entry in enumerate(raw):
        if isinstance(entry, str) and entry.strip():
            patterns.append(entry.strip())
            continue
        report_problem(
            "discarded", ("models", "enabled", str(index)),
            "[config] models.enabled entry %d is not a pattern string; ignoring it", index,
        )
    return patterns


def _settle_model_overrides(data: dict, config: Config) -> None:
    """`[models.overrides]`: per-field patches keyed by `provider/id`."""
    models = data.get("models") if isinstance(data.get("models"), dict) else {}
    raw = models.get("overrides", {})
    if not isinstance(raw, dict):
        report_problem(
            "discarded", ("models", "overrides"),
            "[config] [models.overrides] must be a table of tables keyed by provider/id; ignoring it",
        )
        raw = {}
    overrides: dict[str, dict] = {}
    for ref, table in raw.items():
        if not isinstance(table, dict):
            report_problem(
                "discarded", ("models", "overrides", str(ref)),
                "[config] [models.overrides.%s] must be a table; ignoring it", str(ref),
            )
            continue
        overrides[str(ref)] = dict(table)
    config.models.overrides = overrides


def _apply_brain_providers(config: Config) -> None:
    """Resolve the providers onto `BrainConfig`, with native's reason if it cannot run."""
    from .llm.providers import build_providers

    config.brain.provider_specs = LoaderMap(build_providers(config))
    # Empty after a load: nothing is unconfigured until the process resolves
    # its CLI mode (`llm.providers.resolve_process_auth`), which fills both
    # halves, native's provider and the CLI brains' credential.
    config.brain.unconfigured = LoaderMap()


def _apply_catalogue_layers(config: Config) -> None:
    """Operator-declared provider models and `[models.overrides]` into the catalogue.

    Process-wide, like the alias table. The legacy `[brain.native]
    model_overrides` keep their old reach: keyed by bare id, they apply over the
    default for a model no layer has. A `[models.overrides]` entry naming
    nothing is ignored.
    """
    from .llm.catalog import declared_model, set_config_layers

    operator: dict[str, tuple] = {}
    for provider_id, provider in config.providers.items():
        records = []
        for raw in provider.models:
            try:
                records.append(declared_model(raw, provider_id))
            except (TypeError, ValueError):
                report_problem(
                    "discarded", ("providers", provider_id, "models"),
                    "[config] providers.%s.models has an entry the catalogue cannot read "
                    "(%s); ignoring it", provider_id, str(raw.get("id")),
                )
        if records:
            operator[provider_id] = tuple(records)
    legacy = {
        str(k): v for k, v in (config.brain.native.model_overrides or {}).items()
        if isinstance(v, dict)
    }
    set_config_layers(
        operator=operator,
        overrides={**legacy, **config.models.overrides},
        legacy_override_keys=frozenset(legacy) - frozenset(config.models.overrides),
    )


def _settle_servarr_apps(data: dict, config: Config, environ: Mapping[str, str]) -> None:
    """Give each app its key from the environment, then drop the incomplete.

    The variable wins over an inline `api_key`, as every file credential's
    does. An app with no URL is discarded, since nothing else can supply one;
    an app with no key is left out with a warning, not discarded, because a
    process checking a plan may not have the secrets file the key is in yet.
    Every dropped table, and any raw table the hook refused, is recorded in
    `incomplete_apps`, and one dropped for its key alone in `keyless_apps`.
    Messages name the app and the file, never a value. A name outside
    `SERVARR_APPS` has no secrets file and is left for `_validate_servarr`.

    A skill CLI other than servarr never sees the keys, so the daemon names
    the apps it holds keys for in `SERVARR_DAEMON_KEYED_VAR`. Such an app is
    still keyless here, with no warning, and recorded in `daemon_keyed_apps`
    (#771).
    """
    daemon_keyed = {
        part.strip() for part in environ.get(SERVARR_DAEMON_KEYED_VAR, "").split(",")
    }
    apps = config.servarr.apps
    known = [name for name in apps if name in SERVARR_APPS]
    for name in known:
        value = environ.get(servarr_key_variable(name), "").strip()
        if value:
            apps[name].api_key = value
    keyless: list[str] = []
    for name in known:
        app = apps[name]
        path = ("servarr", "apps", name)
        if not app.url:
            report_problem(
                "discarded", path,
                "[config] [servarr.apps.%s] needs a non-empty url; ignoring the app", name,
            )
        elif not app.api_key:
            if name not in daemon_keyed:
                report_problem(
                    "warning", path,
                    "[config] [servarr.apps.%s] has no API key: set the stack secret %s "
                    "(the variable %s); the app is ignored until then",
                    name, servarr_key_variable(name).lower(), servarr_key_variable(name),
                )
            keyless.append(name)
        else:
            continue
        del apps[name]
    config.servarr.keyless_apps = keyless
    config.servarr.daemon_keyed_apps = [name for name in keyless if name in daemon_keyed]
    section = data.get("servarr")
    raw = section.get("apps") if isinstance(section, dict) else None
    config.servarr.incomplete_apps = (
        [str(name) for name in raw if str(name) not in apps] if isinstance(raw, dict) else []
    )


def _forge_cli_list(raw: object, key: str) -> object:
    """A forge-CLI policy list, tolerating the bare-string hand-edit."""
    if isinstance(raw, str):
        return [raw] if raw else []
    if isinstance(raw, (list, tuple)):
        return [str(entry) for entry in raw]
    report_problem(
        "discarded", key_path(key),
        "[config] %s=%s is not a list of strings; keeping the default", key, Value(raw),
    )
    return _KEEP


def _one_of(*valid: str, fallback: object = _KEEP) -> Hook:
    """A hook for a field whose value must come from a closed vocabulary.

    Warns naming the valid values and keeps the dataclass default, which is the
    established handling for these: an unknown mode is a typo, and picking the
    safe default beats both guessing and refusing to boot. The two settings
    where a wrong value is a *security* decision rather than a mode --
    `email.outbound_approval_floor` and `email.confirm_sender_match` --
    deliberately do not use this and raise instead.

    ``fallback`` replaces the default where the default is the widest value,
    such as the `[nextcloud.sharing]` ceilings: keeping it would turn a typo
    into broader access, so those fall back to the narrowest value instead.

    The hook carries its vocabulary as ``choices``, which is where
    :data:`FIELD_CHOICES` reads it from.
    """
    outcome = "using the default" if fallback is _KEEP else f"using {fallback!r}"

    def hook(raw: object, key: str) -> object:
        if raw in valid:
            return raw
        report_problem(
            "discarded", key_path(key),
            "[config] %s=%s is not a known value (expected %s); %s",
            key, Value(raw), " or ".join(repr(v) for v in valid), outcome,
        )
        return fallback

    hook.choices = tuple(valid)
    return hook


# Per-key parsing that is more than a type coercion but less than a section.
# A hook takes the raw TOML value and the dotted key, and returns the value to
# set -- or `_KEEP` to leave the dataclass default standing.
_CONFIG_HOOKS: dict[str, Hook] = {
    "web.auth": lambda raw, key: normalize_auth_methods(raw) or _KEEP,
    "web.token_storage": _one_of(*WEB_TOKEN_STORAGE_MODES),
    "brain.claude_code.auth": _one_of("", *CLI_AUTH_MODES),
    "nextcloud.sharing.calendars": _one_of(*NEXTCLOUD_SHARING_LEVELS, fallback="off"),
    "nextcloud.sharing.contacts": _one_of(*NEXTCLOUD_SHARING_LEVELS, fallback="off"),
    "brain.native.reasoning_replay": _one_of(*REASONING_REPLAY_MODES),
    "brain.native.prompt_cache_ttl": _one_of(*PROMPT_CACHE_TTLS),
    "brain.native.strict_tool_schemas": _one_of(*STRICT_TOOL_SCHEMA_MODES),
    # 0 is the off switch, so only a negative count is refused.
    "brain.native.tool_failure_nudge_after": _non_negative_int,
    # Normalised from three historical spellings, and the retired `backend` key
    # is warned about rather than ignored -- an operator who wrote
    # `backend = "none"` to keep builds off the container had that honoured
    # until it was retired.
    "developer.container": lambda raw, key: ContainerConfig(
        **_parse_container_block(raw)
    ),
    # A bare string is the plausible hand-edit, and the generic list coercion
    # would iterate it into one rule per character -- eighteen entries that
    # match nothing and warn about nothing. Read it as the single entry it was
    # meant to be.
    "developer.forge_cli_extra_denied": lambda raw, key: _forge_cli_list(raw, key),
    "developer.forge_cli_permit": lambda raw, key: _forge_cli_list(raw, key),
    "devbox.disk_limit": _disk_amount,
    "devbox.disk_min_free": _disk_amount,
    "developer.review": _review_section,
    # Zero files would make the reviewer text-only by configuration.
    "developer.review.file_budget": _positive_int,
    # Zero here is not "no limit": every budget refuses its first request and
    # every lifetime is refused at issue, so the web sign-in locks everyone out.
    "web.auth_step_up_mail_max": _positive_int,
    "web.auth_throttle_max_email": _positive_int,
    "web.auth_throttle_max_ip": _positive_int,
    "web.auth_mail_link_max_email": _positive_int,
    "web.auth_sign_in_code_ttl_minutes": _positive_int,
    "web.auth_step_up_ttl_minutes": _positive_int,
    "web.auth_session_max_days": _positive_int,
    "web.auth_enrol_ttl_hours": _positive_int,
    "web.auth_reset_ttl_hours": _positive_int,
    # Same reason as the review budgets: a zero cap writes an empty tree for a reviewer with tools.
    "developer.review.snapshot_max_bytes": _positive_int,
    "developer.review.snapshot_max_file_bytes": _positive_int,
    # An empty string means "unset" here, not a relative path of `.`.
    "security.sandbox_cache_dir": lambda raw, key: coerce_str(raw or "", key),
    "security.sandbox_cache_max_gb": _positive_float,
    # The default and not a floor of one day: a prune cannot be undone, and a 0
    # may have meant "keep everything".
    "security.credential_history_days": _positive_int,
    "security.credential_audit_days": _positive_int,
    "security.credential_broker.scan_max_bytes": _positive_int,
    "security.credential_broker.leaf_validity_hours": _positive_int,
    # Each of these validates against a closed vocabulary or a path policy and
    # warns in its own terms. They are the validators the walk exists to leave
    # alone.
    "security.sandbox_ro_paths": lambda raw, key: _validate_sandbox_ro_paths(raw),
    "scheduler.email_task_queue": lambda raw, key: _valid_task_queue(raw),
    "email.provider": lambda raw, key: _known_mail_provider(raw, key),
    "email.send_as": _one_of(*SEND_AS_LEVELS),
    # Blank is a value: infer from the port. A typo falls back to it too, and
    # every mode verifies, so the fallback changes the handshake, not the trust.
    "email.imap_security": _one_of(*MAIL_SECURITY_MODES),
    "email.smtp_security": _one_of(*MAIL_SECURITY_MODES),
    # A zero-second long-poll is a round trip that cannot carry news, and it
    # used to be worse than useless: the same number was the `asyncio.wait`
    # deadline for the whole cycle, so `0` cancelled every room mid-flight and
    # turned Talk inbound into a silent no-op (ISSUE-399).
    "scheduler.talk_poll_timeout": _positive_int,
    # Load-bearing arithmetic since ISSUE-399: the cycle's own deadline is
    # `talk_poll_timeout + talk_poll_wait`, so a negative here puts the deadline
    # back *inside* the server's hold and restores the defect that pair exists
    # to remove.
    "scheduler.talk_poll_wait": _positive_float,
    # 0 is a mode here (every cycle a full sweep, i.e. no gate), which is why
    # this one is non-negative rather than positive. A negative is a typo that
    # would read as that mode without saying so.
    "scheduler.talk_poll_full_sweep_interval": _non_negative_int,
    # Positive rather than non-negative, unlike the sweep interval above, and
    # the difference is not stylistic. `0` there is a *mode* (every cycle a
    # full sweep, i.e. no gate); here it is a loop. The reconciliation pass
    # re-runs `list_conversations` — the endpoint that enumerates every
    # conversation and computes `lastMessage` for each, the expensive one this
    # whole design exists to stop calling six times a minute — so a zero
    # interval reissues it as fast as the loop can schedule it.
    "talk.signaling.room_sync_interval": _positive_int,
    # At `0` the ceiling clamps every reconnect delay to zero rather than
    # crashing: `backoff_delay` raises its floor to meet the ceiling, so a
    # watcher failing at connect (bad URL, refused TLS) reconnects as fast as
    # the loop can schedule it — which is the one thing the jittered floor is
    # there to prevent.
    "talk.signaling.reconnect_backoff_max": _positive_int,
    "servarr.apps": _servarr_apps,
    # A zero timeout would refuse every lookup or release search before it
    # started, which reads as the arr being down.
    "servarr.lookup_timeout_seconds": _positive_int,
    "servarr.release_search_timeout_seconds": _positive_int,
    # A provider's secret calendar address, polled once per interval per feed.
    "sharing.ics_poll_interval": _at_least(ICS_POLL_INTERVAL_MIN),
    # Zero bytes would refuse every feed as too large.
    "sharing.ics_max_bytes": _positive_int,
    # 0 is a mode in both: no feeds, and no writes to Istota's own calendar.
    "sharing.ics_max_feeds_per_user": _non_negative_int,
    "sharing.events_per_task": _non_negative_int,
    "sharing.ocm.max_pending_per_user": _positive_int,
    "sharing.ocm.pending_days": _positive_int,
    "sharing.ocm.max_discovery_fetches_per_minute": _positive_int,
    "secret_links.ttl_seconds": _between(*SECRET_LINK_TTL_RANGE),
    "secret_links.job_link_ttl_seconds": _between(*DRAFT_LINK_TTL_RANGE),
    "email.draft_link_ttl_seconds": _between(*DRAFT_LINK_TTL_RANGE),
    "email.stranger_classifier_timeout_seconds": _float_at_least(DRAFT_REPLY_TIMEOUT_MIN),
    "email.filed_mail_digest_hour": _between(0, 23),
    "email.draft_reply_timeout_seconds": _float_at_least(DRAFT_REPLY_TIMEOUT_MIN),
    "email.draft_reply_decision_retention_days": _non_negative_int,
    "email.thread_grant_idle_days": _thread_grant_idle_days,
    "email.shared_address": _shared_address,
    "email.alias.recipient_headers": _alias_recipient_headers,
    "email.alias.local_part_length": _alias_local_part_length,
    # 0 is unlimited, so a negative value cannot be clamped to it.
    "email.alias.max_aliases_per_user": _non_negative_int,
    # Zero would accept an alias's mail and keep none of it.
    "email.alias.max_filed_per_alias": _positive_int,
    "email.alias.max_filed_per_alias_per_hour": _positive_int,
    "email.alias.max_body_chars": _positive_int,
    "email.alias.reserved_local_parts": _alias_reserved_local_parts,
    # Strict, so `istota-stack`'s own reader of this table has one rule to copy.
    "vpn.enabled": _only_boolean,
    "vpn.all_sites": _only_boolean,
    # Off is the looser answer, so a mistake is on.
    "vpn.owned_only": functools.partial(_only_boolean, otherwise=True),
    "traffic.review_every_days": _at_least(1),
    "i18n.languages": _i18n_languages,
    "money.fx_sources": _fx_sources,
    "i18n.batch_size": _between(*I18N_BATCH_SIZE_RANGE),
    "i18n.timeout_seconds": _float_at_least(I18N_TIMEOUT_MIN),
    # 0 is the off switch for new translation, so only a negative count is refused.
    "i18n.max_strings_per_hour": _non_negative_int,
    "brain.claude_code.advisor_model": _advisor_model,
    # 0 means unlimited here, so a negative value cannot be clamped to 0 -- that
    # reads as the opposite of what someone typing one meant.
    "health.max_document_bytes": _non_negative_int,
    # Same rule, and here the wrong direction is a security one: 0 is unlimited,
    # so clamping a negative value to it would remove the cap on shared-credential
    # fetches rather than tighten it. `_non_negative_int` keeps the shipped 10.
    "security.vault_fetch_limit_per_task": _non_negative_int,
    "security.skill_proxy_max_connections": _positive_int,
    "security.skill_proxy_max_concurrent": _positive_int,
    "security.skill_proxy_max_output_mb": _positive_int,
    "security.network_proxy_max_connections": _positive_int,
    "security.vault_writes_per_task": _non_negative_int,
    "security.alias_mints_per_task": _non_negative_int,
    "security.scheduled_job_max_unapproved": _one_of(*JOB_REACH_LEVELS, fallback="limited"),
    "security.outbound.url_checks": _one_of(*URL_CHECK_MODES, fallback="hold"),
    "security.outbound.url_classifier_timeout_seconds": _float_at_least(1.0),
    "security.wallet_requests_per_task": _non_negative_int,
    "security.wallet_fills_per_purchase": _non_negative_int,
    "security.wallet_authorization_minutes": _wallet_authorization_minutes,
    # A brain name is compared literally downstream, so surrounding whitespace
    # in a rendered config is a name that matches nothing.
    "brain.fallback": lambda raw, key: (
        raw.strip() if isinstance(raw, str) else _warn(key, raw, "a brain kind")
    ),
    # Both sides are stringified: a TOML table can key on a bare word and value
    # it with a number, and every consumer of this map indexes it with strings.
    "brain.source_type_overrides": lambda raw, key: (
        {str(k): str(v) for k, v in raw.items()}
        if isinstance(raw, dict)
        else _warn(key, raw, "a table")
    ),
    # Same reason as `brain.fallback`, one level down: each entry is compared
    # literally against the buildable kinds, so a stray space in a rendered
    # config is a name that matches nothing and grants nothing — and this list
    # is the gate on which brains a room may pin, so a silently inert entry
    # reads to an operator as a feature that does not work. An empty string
    # survives the generic list coercion and would sit in the admin config view
    # as a kind, so blanks go too. Stringified for the reason the override
    # map's values are: TOML will hold a bare number quite happily.
    "brain.room_selectable": lambda raw, key: (
        [name for name in (str(entry).strip() for entry in raw) if name]
        if isinstance(raw, (list, tuple))
        else _warn(key, raw, "a list of brain kinds")
    ),
}


FIELD_CHOICES: dict[tuple[str, ...], tuple[str, ...]] = {
    ("web", "token_storage"): _CONFIG_HOOKS["web.token_storage"].choices,
    ("security", "scheduled_job_max_unapproved"): JOB_REACH_LEVELS,
    ("security", "outbound", "url_checks"): URL_CHECK_MODES,
    ("nextcloud", "sharing", "calendars"): _CONFIG_HOOKS["nextcloud.sharing.calendars"].choices,
    ("nextcloud", "sharing", "contacts"): _CONFIG_HOOKS["nextcloud.sharing.contacts"].choices,
    ("email", "outbound_approval_floor"): OUTBOUND_APPROVAL_POLICIES,
    # Empty is a value here: follow the floor.
    ("email", "outbound_approval_default"): ("",) + OUTBOUND_APPROVAL_POLICIES,
    ("email", "confirm_sender_match"): CONFIRM_SENDER_MATCH_POLICIES,
    ("email", "send_as"): SEND_AS_LEVELS,
    ("email", "imap_security"): MAIL_SECURITY_MODES,
    ("email", "smtp_security"): MAIL_SECURITY_MODES,
    ("brain", "kind"): BRAIN_KINDS,
    # Empty is a value here: derived per process from the environment.
    ("brain", "claude_code", "auth"): _CONFIG_HOOKS["brain.claude_code.auth"].choices,
    # Empty is a value here: no failover (ISSUE-362).
    ("brain", "fallback"): BRAIN_KINDS + ("",),
    # Empty is a value here: not set, which only an enabled VPN minds.
    ("vpn", "provider"): ("",) + VPN_PROVIDERS,
    ("vpn", "when_down"): VPN_WHEN_DOWN,
    ("speech_gate", "mode"): SPEECH_GATE_MODES,
    ("web", "map", "provider"): map_provider_names(),
    ("logging", "output"): LOGGING_OUTPUTS,
    ("push", "content"): PUSH_CONTENT_MODES,
    ("push", "delivery"): PUSH_DELIVERY_MODES,
}
"""Closed vocabularies, by path: a field whose value must be one of these.

Each tuple is the validator's own constant, so a form offering the choices and
the code checking them cannot disagree.
"""

MULTI_CHOICES: dict[tuple[str, ...], Callable[[], tuple[str, ...]]] = {
    ("web", "auth"): lambda: WEB_AUTH_METHODS,
    ("brain", "room_selectable"): lambda: BRAIN_KINDS,
    ("vpn", "uses"): lambda: VPN_PARTS,
    ("experimental", "features"): lambda: tuple(_known_features()),
}
"""List fields whose elements come from a vocabulary, by path.

Callables, so a vocabulary owned by a module the config-load path does not
import is read only when a caller asks.
"""


def _known_features() -> dict[str, str]:
    from .experimental import KNOWN_FEATURES

    return KNOWN_FEATURES


SECRET_ENV_OVERRIDES: tuple[tuple[str, str, str], ...] = (
    # Environment variable overrides for secrets (allows EnvironmentFile= usage).
    # Naming convention: ISTOTA_<SECTION>_<FIELD>, matching the config dataclass
    # path. Same convention as docker-compose env vars — single source of truth
    # for "where does this credential come from" across all deploy paths.
    ("ISTOTA_NEXTCLOUD_APP_PASSWORD", "nextcloud", "app_password"),
    # `[caldav]` is the calendar credential of an install with no Nextcloud,
    # and without this row the config file would be its only route in.
    # Redaction needs no companion entry: `password` is caught by
    # `admin_config_view.SECRET_NAME_PATTERNS` on its name.
    ("ISTOTA_CALDAV_PASSWORD", "caldav", "password"),
    ("ISTOTA_EMAIL_IMAP_PASSWORD", "email", "imap_password"),
    ("ISTOTA_EMAIL_SMTP_PASSWORD", "email", "smtp_password"),
    ("ISTOTA_DEVELOPER_GITLAB_TOKEN", "developer", "gitlab_token"),
    ("ISTOTA_DEVELOPER_GITHUB_TOKEN", "developer", "github_token"),
    ("ISTOTA_GOOGLE_WORKSPACE_CLIENT_SECRET", "google_workspace", "client_secret"),
    ("ISTOTA_WEB_OAUTH2_CLIENT_SECRET", "web", "oauth2_client_secret"),
    ("ISTOTA_WEB_SESSION_SECRET_KEY", "web", "session_secret_key"),
    ("ISTOTA_SMS_TWILIO_ACCOUNT_SID", "sms.twilio", "account_sid"),
    ("ISTOTA_SMS_TWILIO_AUTH_TOKEN", "sms.twilio", "auth_token"),
    ("ISTOTA_SMS_TWILIO_API_KEY_SID", "sms.twilio", "api_key_sid"),
    ("ISTOTA_SMS_TWILIO_API_KEY_SECRET", "sms.twilio", "api_key_secret"),
    (
        "ISTOTA_SMS_TWILIO_MESSAGING_SERVICE_SID",
        "sms.twilio",
        "messaging_service_sid",
    ),
    ("ISTOTA_SMS_TELNYX_API_KEY", "sms.telnyx", "api_key"),
    ("ISTOTA_SMS_TELNYX_PUBLIC_KEY", "sms.telnyx", "public_key"),
    (
        "ISTOTA_SMS_TELNYX_MESSAGING_PROFILE_ID",
        "sms.telnyx",
        "messaging_profile_id",
    ),
    # The section moved under `cloud` and the variable names deliberately
    # did not: these three are what an existing `secrets.env` carries, on a
    # deployment whose config the role rewrites but whose environment file
    # it does not. A rename here would take every Cloud deployment's
    # credentials away at the upgrade that nested the block.
    ("ISTOTA_WHATSAPP_ACCESS_TOKEN", "whatsapp.cloud", "access_token"),
    ("ISTOTA_WHATSAPP_APP_SECRET", "whatsapp.cloud", "app_secret"),
    ("ISTOTA_WHATSAPP_VERIFY_TOKEN", "whatsapp.cloud", "verify_token"),
)
"""``(env var, section, field)``: credentials the environment sets over the file.

``ISTOTA_BRAIN_NATIVE_API_KEY``, ``ISTOTA_BRAIN_NATIVE_EXTRA_HEADERS`` and
``servarr_key_variable(app)`` are read beside this table, not in it.
"""


def _token_storage_from_env(raw: str) -> object:
    value = raw.strip()
    if not value:
        return _KEEP
    if value in WEB_TOKEN_STORAGE_MODES:
        return value
    report_problem(
        "warning", ("web", "token_storage"),
        "ISTOTA_WEB_TOKEN_STORAGE=%r is not a known value; ignoring", value,
    )
    return _KEEP


ENV_OVERRIDES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # Docker-path override for the web token-storage mode (not a secret, but it
    # rides the same env channel as the other web knobs so the compose file can
    # default the demo stack to encrypted without templating TOML).
    ("ISTOTA_WEB_TOKEN_STORAGE", ("web", "token_storage")),
    # Web auth-mode override. Same validation as the TOML parse.
    ("ISTOTA_WEB_AUTH", ("web", "auth")),
    ("ISTOTA_APNS_KEY_PATH", ("push", "apns_key_path")),
    ("ISTOTA_PUSH_SIGNING_KEY_PATH", ("push", "signing_key_path")),
    ("ISTOTA_PUSH_RELAY_URL", ("push", "relay_url")),
)
"""``(env var, path)``: non-secret settings the environment sets over the file.

A key here is not changed by editing the file while the variable is set.
``ISTOTA_DEFAULT_LOG_FILE`` is absent on purpose: it is a default the file
overrides, not an override of the file.
"""

_ENV_OVERRIDE_PARSERS: dict[str, Callable[[str], object]] = {
    "ISTOTA_APNS_KEY_PATH": lambda raw: raw.strip() or _KEEP,
    "ISTOTA_PUSH_SIGNING_KEY_PATH": lambda raw: raw.strip() or _KEEP,
    "ISTOTA_PUSH_RELAY_URL": lambda raw: raw.strip() or _KEEP,
    "ISTOTA_WEB_TOKEN_STORAGE": _token_storage_from_env,
    "ISTOTA_WEB_AUTH": lambda raw: normalize_auth_methods(raw, kind="warning") or _KEEP,
}

def _map_document(data: dict, config: Config) -> list[str]:
    """The mechanical half of the load, into ``config``; the unknown keys.

    Every field whose TOML key is its own name and whose only requirement is
    its declared type. See `istota.config_mapper` for why this is a walk over
    the dataclasses rather than a line per key -- three classes of defect came
    out of the second copy of the schema this replaces. Sections carrying real
    judgement are named in `_HANDWRITTEN` and parsed by hand in `load_config`;
    the walk neither maps nor reports those.
    """
    # Before the walk, not after: this rewrites a pre-adapter `[whatsapp]` into
    # the nested shape the dataclasses now declare, so what the walk sees is an
    # ordinary section and the unknown-key report stays honest about it.
    # Read before the rename below rewrites it: only the old spelling can be a
    # pre-split config, so only it gets `_migrate_workspace_fields`'s reading.
    old_mount_spelling = (
        "nextcloud_mount_path" in data and "workspace_mount_path" not in data
    )
    normalize_legacy_document(data)

    unknown: list[str] = []
    apply_section(
        config, data, hooks=_CONFIG_HOOKS, unknown=unknown,
        skip=_HANDWRITTEN, reject=_NOT_CONFIGURATION,
    )
    if "providers" in data:
        config.providers = _providers(data["providers"], "providers")
    _settle_private_hosts(config, data)
    _settle_vpn(config, data)
    _settle_transcription(config)
    _migrate_workspace_fields(data, config, old_mount_spelling=old_mount_spelling)
    if config.workspace_path is None:
        config.workspace_path = config.workspace_mount_path
    _apply_renamed_keys(data, config)
    # Before the legacy defaults, so a `[brain.tmux]` model the deployment ran
    # on outranks the top-level key both used to inherit.
    _retire_tmux_brain(data, config)
    # After the walk, so a `[brain.claude_code] model` in the same file wins
    # over the top-level key it replaces, and before anything reads a brain
    # block: `_validate_alias_overrides` in `load_config` resolves names
    # through the brain.
    _apply_legacy_brain_defaults(data, config)
    _default_broker_to_boundary(data, config)
    config.brain.claude_code.boundary = LoaderMap({
        "sandbox": config.security.sandbox_enabled,
        "network": config.security.network.enabled,
    })
    _default_warn_on_missing_to_authserv_id(data, config)
    _settle_catchall(data, config)
    _settle_shared_address(config)
    # The walk sets fields after construction, so `__post_init__` saw the default.
    config.web.chat.attachment_extensions = admit_weba(config.web.chat.attachment_extensions)
    return unknown


def _settle_private_hosts(config: Config, data: dict) -> None:
    """Validate ``[private_hosts]`` into ``Config.private_hosts`` and each consumer.

    Runs after :func:`fold_section_private_hosts`, so the old spellings are in
    the table by now. Consumers keep reading their own field. A bad shape is a
    ``discarded`` problem and grants nothing; a malformed host name is kept and
    warned about, since it matches nothing and the admin view shows what was
    written.
    """
    table = data.get("private_hosts")
    grants: dict[str, list[str]] = {}
    for host, consumers in (table.items() if isinstance(table, dict) else ()):
        if isinstance(consumers, dict):
            report_problem(
                "discarded", ("private_hosts", host),
                "[private_hosts] %r is a table: a host name with dots must be quoted, "
                'as in "wiki.example.internal" = ["browser"]; it grants nothing',
                host,
            )
            continue
        if not isinstance(consumers, list):
            report_problem(
                "discarded", ("private_hosts", host),
                "[private_hosts] %r must be a list of consumers; it grants nothing", host,
            )
            continue
        named: list[str] = []
        for consumer in consumers:
            if consumer not in PRIVATE_HOST_CONSUMERS:
                report_problem(
                    "discarded", ("private_hosts", host),
                    "[private_hosts] %r names %r, which is not a consumer (%s); it is ignored",
                    host, consumer, ", ".join(PRIVATE_HOST_CONSUMERS),
                )
            elif consumer in PRIVATE_HOST_EXACT_CONSUMERS and is_wildcard_host(host):
                report_problem(
                    "discarded", ("private_hosts", host),
                    "[private_hosts] %r names %r, which takes exact names only; that grant is "
                    "ignored (write each host on its own line)", host, consumer,
                )
            elif consumer not in named:
                named.append(consumer)
        grants[host] = named

    config.private_hosts = grants
    _warn_malformed_private_hosts(grants)
    _warn_browser_wildcards(grants)
    for consumer in PRIVATE_HOST_CONSUMERS:
        hosts: list[str] = []
        for host, named in grants.items():
            if consumer in named and host.strip() not in hosts:
                hosts.append(host.strip())
        getattr(config, consumer).private_hosts = hosts


def _ipv4_interface(value: str) -> str | None:
    """``value`` as ``address/prefix``, or None when it is not one IPv4 interface."""
    try:
        return str(ipaddress.IPv4Interface(value))
    except ValueError:
        return None


def _is_ipv4_endpoint(value: str) -> bool:
    host, _, port = value.rpartition(":")
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        return False
    return bool(re.fullmatch(r"[0-9]{1,5}", port)) and 0 < int(port) <= 65535


#: A WireGuard key, 32 bytes of base64, wherever it was pasted.
_WIREGUARD_KEY = re.compile(r"[A-Za-z0-9+/]{43}=")


def without_wireguard_keys(text: str) -> str:
    """``text`` with every key cut out, for a message that repeats a setting: a
    private key pasted into the wrong field must not reach a log or a page."""
    return _WIREGUARD_KEY.sub("(a key)", text)


def _is_wireguard_key(value: str) -> bool:
    try:
        return len(base64.b64decode(value, validate=True)) == 32
    except (binascii.Error, ValueError):
        return False


def _is_vpn_place(value: str) -> bool:
    # These become the VPN container's environment, comma-separated.
    return any(ch.isalpha() for ch in value) and all(
        ch.isalpha() or ch in " -'." for ch in value
    )


def _is_vpn_exit_place(value: str) -> bool:
    # A comma too: these cross as JSON, and Mullvad itself writes "New York, NY".
    return len(value) <= _VPN_MAX_PLACE_CHARS and _is_vpn_place(value.replace(",", " "))


# A leading `*.` is taken off before this is asked: an entry covers its subdomains anyway.
_VPN_HOST_RULE = (
    lambda value: re.fullmatch(PRIVATE_HOST_PATTERN, value),
    "a host name alone, with no scheme, port or path; a wildcard is only *. at the start",
)

# The name reaches a command line and the browser's environment. `istota-stack`
# has a copy of these, held to them by `TestTheVpnReader`.
_VPN_EXIT_NAME = r"[a-z][a-z0-9_]{0,31}"
_VPN_EXIT_RELAY = r"[a-z]{2}-[a-z]{3}-wg-[0-9]{3}"
_VPN_MAX_EXITS = 16
_VPN_MAX_PLACE_CHARS = 64

_VPN_ENTRY_RULES: dict[str, tuple[Callable[[str], object], str]] = {
    "uses": (
        lambda value: value in VPN_PARTS,
        f"{', '.join(VPN_PARTS[:-1])} or {VPN_PARTS[-1]}",
    ),
    "hosts": _VPN_HOST_RULE,
    "direct_hosts": _VPN_HOST_RULE,
    "countries": (_is_vpn_place, "letters, spaces, hyphens, apostrophes and full stops"),
    "cities": (_is_vpn_place, "letters, spaces, hyphens, apostrophes and full stops"),
    "relays": (
        lambda value: re.fullmatch(r"[a-z0-9.-]+", value),
        "lowercase letters, digits, hyphens and dots",
    ),
}


def _vpn_host(entry: str) -> str:
    return normal_host(entry).removeprefix("*.")


def _vpn_exit_place(written: dict) -> dict[str, str] | None:
    """An exit's table with both of its keys, or None when anything in it is wrong:
    without its city, or with a misspelt key left out, it would be a whole country."""
    if not set(written) <= {"country", "city"}:
        return None
    if not all(isinstance(value, str) for value in written.values()):
        return None
    country, city = written.get("country", "").strip(), written.get("city", "").strip()
    if not _is_vpn_exit_place(country) or (city and not _is_vpn_exit_place(city)):
        return None
    return {"country": country, "city": city}


def _settle_transcription(config: Config) -> None:
    """Report a model nothing can load. The value stays, so that doctor and the
    admin page show what was written; no recording is transcribed with it."""
    config.transcription.model = config.transcription.model.strip()
    problem = config.transcription.problem()
    if problem:
        report_problem("discarded", ("transcription", "model"), "%s", problem)


def _settle_vpn_exits(vpn: VpnConfig) -> None:
    """Validate ``[vpn] exits`` and ``host_exits``.

    What would send a read out through an exit nobody chose is kept in a form
    that fails it: an exit with no relays, a host naming no exit.
    """
    def discarded(key: str, message: str, written: object, *args: object) -> None:
        report_problem(
            "discarded", ("vpn", key), "[vpn] %s: " + message, key, without_wireguard_keys(repr(written)), *args,
        )

    exits: dict[str, list[str] | dict[str, str]] = {}
    for name, written in vpn.exits.items():
        if not re.fullmatch(_VPN_EXIT_NAME, name) or name == DEFAULT_EXIT:
            discarded(
                "exits", "ignoring %s; a name is a lowercase letter, then up to 31 lowercase letters, "
                "digits and underscores, and is not %s", name, DEFAULT_EXIT,
            )
            continue
        relays: list[str] = []
        dropped: list[object] = []
        for entry in written if isinstance(written, list) else []:
            relay = entry.strip() if isinstance(entry, str) else ""
            if not re.fullmatch(_VPN_EXIT_RELAY, relay):
                dropped.append(entry)
            elif relay not in relays:
                relays.append(relay)
        if len(relays) > MAX_EXIT_RELAYS:
            discarded("exits", "ignoring %s; an exit has at most %d relays", name, MAX_EXIT_RELAYS)
            continue
        if len(exits) == _VPN_MAX_EXITS:
            discarded("exits", "ignoring %s; there are at most %d exits", name, _VPN_MAX_EXITS)
            continue
        if dropped:
            discarded(
                "exits", 'ignoring %s in %s; an entry is a Mullvad WireGuard relay, such as "se-mma-wg-101"',
                dropped, name,
            )
        if isinstance(written, dict):
            place = _vpn_exit_place(written)
            if place is not None:
                exits[name] = place
                continue
            discarded(
                "exits", 'ignoring %s in %s; a place is { country = "Sweden", city = "Malmö" }, the city '
                "optional and nothing else in it, each in letters, spaces, hyphens, apostrophes, full stops "
                "and commas and at most %d characters", written, name, _VPN_MAX_PLACE_CHARS,
            )
        if not relays:
            discarded("exits", "%s has no relay, so what is read through it fails", name)
        exits[name] = relays
    vpn.exits = exits

    host_exits: dict[str, str] = {}
    is_host, accepted = _VPN_HOST_RULE
    for written_host, written in vpn.host_exits.items():
        host = _vpn_host(written_host)
        if isinstance(written, dict):
            discarded(
                "host_exits", "ignoring %s, which is a table; a host name with dots must be quoted, "
                'as in "example.com" = "malmo"', written_host,
            )
            continue
        if not is_host(host):
            discarded("host_exits", "ignoring %s; it must be %s", written_host, accepted)
            continue
        # A value that cannot be a name is not repeated: it may be a pasted key.
        name = written.strip() if isinstance(written, str) else ""
        if not re.fullmatch(_VPN_EXIT_NAME, name):
            name = ""
        if name not in exits and name != DEFAULT_EXIT:
            discarded("host_exits", "%s names no exit in exits, so its reads fail", host)
        elif host in host_exits and host_exits[host] != name:
            discarded("host_exits", "%s has two exits, so its reads fail", host)
            name = ""
        host_exits[host] = name
    vpn.host_exits = host_exits

    if vpn.provider and vpn.provider != VPN_EXITS_PROVIDER:
        for key in ("exits", "host_exits"):
            if getattr(vpn, key):
                discarded(
                    key, "it needs provider %s, so what is read through it fails", VPN_EXITS_PROVIDER,
                )


def _settle_vpn(config: Config, data: dict) -> None:
    """Drop the bad entries of ``[vpn]``'s lists and say what cannot work.

    A list that had content and kept none of it goes into ``emptied_exits``,
    whether the walk dropped it (a bare string, say) or this did. ``uses`` in
    that state is every part again: as none, a typing mistake would send every
    read out directly. ``when_down`` is ``block`` for the same reason when what
    was written is not one of its words. Any other invalid single value is kept, so the admin page
    shows what was written and ``VpnConfig.problem`` names it.
    """
    vpn = config.vpn
    table = data.get("vpn")
    if not isinstance(table, dict):
        return

    for name, (is_valid, accepted) in _VPN_ENTRY_RULES.items():
        kept: list[str] = []
        dropped: list[str] = []
        for entry in getattr(vpn, name):
            value = entry.strip()
            if name in ("hosts", "direct_hosts"):
                value = _vpn_host(entry)
            if not is_valid(value):
                dropped.append(entry)
            elif value not in kept:
                kept.append(value)
        setattr(vpn, name, kept)
        if dropped:
            report_problem(
                "discarded", ("vpn", name),
                "[vpn] %s: ignoring %s; an entry is %s",
                name, without_wireguard_keys(", ".join(repr(entry) for entry in dropped)), accepted,
            )
    if not vpn.uses and table.get("uses") != []:
        vpn.uses = list(VPN_PARTS)
    # From the raw table: the walk leaves the default for a value of another type.
    written = table.get("when_down", vpn.when_down)
    vpn.when_down = written.strip() if isinstance(written, str) else ""
    if vpn.when_down not in VPN_WHEN_DOWN:
        vpn.when_down = "block"
        report_problem(
            "discarded", ("vpn", "when_down"),
            "[vpn] when_down: %s is not %s; using block",
            without_wireguard_keys(repr(written)), " or ".join(VPN_WHEN_DOWN),
        )
    vpn.emptied_exits = tuple(
        name for name in VPN_EXIT_KEYS
        if table.get(name) not in (None, [], "") and not getattr(vpn, name)
    )

    for name in ("provider", "address", "endpoint", "public_key"):
        setattr(vpn, name, getattr(vpn, name).strip())
    _settle_vpn_exits(vpn)
    interface = _ipv4_interface(vpn.address)
    if interface is not None:
        vpn.address = interface
    else:
        try:
            ipaddress.IPv6Interface(vpn.address)
        except ValueError:
            pass
        else:
            report_problem(
                "discarded", ("vpn", "address"),
                "[vpn] address %r is IPv6 and is ignored; the tunnel uses the IPv4 "
                "address in the provider's WireGuard config", vpn.address,
            )
            vpn.address = ""

    if vpn.provider == "custom":
        ignored = [(name, 'provider "custom" is one server') for name in VPN_EXIT_KEYS]
    else:
        ignored = [
            (name, 'it is only for provider "custom"') for name in ("endpoint", "public_key")
        ] if vpn.provider else []
        if vpn.relays:
            ignored += [(name, "relays is set") for name in ("countries", "cities")]
    for name, reason in ignored:
        if getattr(vpn, name):
            report_problem("warning", ("vpn", name), "[vpn] %s is ignored: %s", name, reason)

    problem = vpn.problem()
    if problem:
        report_problem("warning", ("vpn", "enabled"), "%s; the VPN does not start", problem)


def _default_warn_on_missing_to_authserv_id(data: dict, config: Config) -> None:
    """Setting `authserv_id` says the MTA stamps, which is when a stamp with no
    DMARC verdict should warn (ISSUE-746). A value the operator wrote is kept."""
    email = data.get("email")
    named = email if isinstance(email, dict) else {}
    # The walk skips `authserv_id` (`_PARSED_BY_HAND`), so read the document.
    authserv_id = named.get("authserv_id")
    if "dmarc_canary_warn_on_missing" not in named:
        config.email.dmarc_canary_warn_on_missing = (
            isinstance(authserv_id, str) and bool(authserv_id.strip())
        )


def _default_broker_to_boundary(data: dict, config: Config) -> None:
    """Resolve the broker switches a document leaves unnamed.

    Without the sandbox and the network proxy a placeholder has nowhere to be
    substituted, and broker mode never falls back to a raw value, so a default
    of on would break git, the forge CLIs and every vault read on an install
    without them (a checkout running ``istota serve``). bwrap exists only on Linux, and a Linux daemon whose
    sandbox cannot be built refuses to start, so the platform is the probe
    this path may not spawn. A value the operator wrote is kept as written.
    """
    security = data.get("security")
    broker = security.get("credential_broker") if isinstance(security, dict) else None
    named = broker if isinstance(broker, dict) else {}
    settings = config.security.credential_broker
    if "enabled" not in named:
        settings.enabled = bool(
            sys.platform.startswith("linux")
            and config.security.sandbox_enabled
            and config.security.network.enabled
        )
    if "enforce_reveal" not in named:
        settings.enforce_reveal = settings.enabled


def config_from_document(data: dict) -> Config:
    """A ``Config`` from a TOML document, through the mapping `load_config` uses.

    Only that mapping: no file, no environment overrides, no admins file, no
    database overlays and no process-wide side effects (the alias table). For
    a caller that has to act on exactly what a document says before it is
    written, as the first-run setup's connection checks do; an exported
    `ISTOTA_BRAIN_NATIVE_API_KEY` must not stand in for the key being tested.
    """
    config = Config()
    # The mapping rewrites legacy sections in place; the caller's document is
    # still the one it means to write.
    data = copy.deepcopy(data)
    _map_document(data, config)
    _settle_providers(data, config, {})
    _apply_brain_providers(config)
    _settle_servarr_apps(data, config, {})
    _map_users(data, config)
    return config


def _map_users(data: dict, config: Config) -> None:
    """The `[users.<id>]` blocks, which the walk leaves to `_parse_user_data`."""
    from .lib.user_ids import user_id_index

    users = data.get("users") or {}
    user_id_index(users)
    for user_id, user_data in users.items():
        config.users[user_id] = _parse_user_data(user_data, user_id)


def load_config(
    config_path: Path | None = None, *, apply_db_overlays: bool = True,
) -> Config:
    """Load TOML and environment configuration, normally with DB overlays.

    With ``apply_db_overlays=False``, return the prospective file/env view
    without database reads, credential imports, cleanup or briefing seeding.
    Alias and model tables still change process-wide; inspect prospective
    configurations in a short-lived process, as apply validation does.
    """
    if config_path is None:
        # `ISTOTA_CONFIG_PATH` lets a parent process (e.g. the scheduler)
        # propagate its loaded config to subprocesses whose cwd no longer
        # contains the relative `config/config.toml` candidate.
        env_path = os.environ.get("ISTOTA_CONFIG_PATH")
        if env_path:
            candidate = Path(env_path)
            if candidate.exists():
                config_path = candidate

    if config_path is None:
        # Look for config in standard locations
        candidates = [
            Path("config/config.toml"),
            Path.home() / "src/config/config.toml",
            Path.home() / ".config/istota/config.toml",
            Path("/etc/istota/config.toml"),
        ]
        for candidate in candidates:
            try:
                if candidate.exists():
                    config_path = candidate
                    break
            except PermissionError:
                continue

    if config_path is None or not config_path.exists():
        # Return default config
        return Config()

    with open(config_path, "rb") as f:
        data = tomli.load(f)

    if isinstance(data.get("scheduler"), dict) and "vault_sync_interval" in data["scheduler"]:
        report_problem(
            "retired", ("scheduler", "vault_sync_interval"),
            "[scheduler] vault_sync_interval is retired and ignored",
        )

    config = Config()
    config.config_path = config_path
    unknown = _map_document(data, config)
    report_unknown(unknown, config_path)

    _map_users(data, config)

    if "email" in data:
        # The one genuinely cross-field parse in the file, and the reason it
        # cannot be a hook: `confirm_sender_match = "verify"` is only meaningful
        # with an authserv-id to scope the verdict to -- unscoped, the verdict
        # comes off whichever header arrived on top, which the sender writes.
        # So the validator has to see both, which means it runs after the walk
        # has settled `authserv_id` rather than while it is setting fields.
        #
        # Both of these raise rather than warning-and-defaulting. There is no
        # safe value to fall back to: one names an inbound authentication
        # policy and the other an outbound approval floor, and picking either
        # direction overrides an operator who meant the other.
        email = data["email"]
        config.email.authserv_id = _validate_authserv_id(
            email.get("authserv_id", config.email.authserv_id)
        )
        config.email.confirm_sender_match = _validate_confirm_sender_match(
            email.get("confirm_sender_match", config.email.confirm_sender_match),
            config.email.authserv_id,
        )
        config.email.outbound_approval_floor = _validate_outbound_approval_floor(
            email.get("outbound_approval_floor", config.email.outbound_approval_floor)
        )
        config.email.outbound_approval_default = _validate_outbound_approval_default(
            email.get("outbound_approval_default", config.email.outbound_approval_default),
            config.email.outbound_approval_floor,
        )

    if "ntfy" in data:
        report_problem(
            "retired", ("ntfy",),
            "[ntfy] block in config.toml is no longer used — ntfy is now per-user "
            "and configured via the secrets table (web settings or `istota secret`)."
        )

    if "skills" in data:
        # The [skills] section is obsolete: progressive disclosure collapsed
        # into the single-axis selection model (selected ⇒ eager, else ⇒ menu),
        # so there are no skill-routing knobs left. Warn but don't fail so an
        # operator's stale config keeps loading.
        report_problem(
            "retired", ("skills",),
            "[skills] block in config.toml is no longer used — skill disclosure "
            "is now intrinsic (no progressive_disclosure / always_eager / "
            "auto_lazy_threshold_chars knobs)."
        )

    # [models] table — operator-controlled alias registry. The mapping is
    # parsed here, then applied globally below via brain._roles.set_alias_overrides
    # after every other config layer has settled. Each brain consults the
    # global override table inside its own resolve_alias() call. The old
    # [models.roles] key is a HARD RENAME — no longer read; a stale one still
    # present logs a one-time migration WARNING (detection only, not honoured).
    if "models" in data:
        models_section = data["models"]
        if not isinstance(models_section, dict):
            report_problem(
                "discarded", ("models",),
                "[config] [models] must be a table, got %s; ignoring the section",
                type(models_section).__name__,
            )
            models_section = {}
        aliases = models_section.get("aliases", {})
        if not isinstance(aliases, dict):
            report_problem(
                "discarded", ("models", "aliases"),
                "[config] [models.aliases] must be a table, got %s; ignoring the section",
                type(aliases).__name__,
            )
            aliases = {}
        if "roles" in models_section:
            report_problem(
                "retired", ("models", "roles"),
                "[models.roles] is ignored — rename it to [models.aliases]. "
                "The old key no longer configures anything."
            )
        # Preserve each alias value verbatim: a bare string (legacy flat) or a
        # per-namespace table stays as-is. set_alias_overrides normalizes both
        # shapes (and drops malformed values with a warning) — keeping the raw
        # structure here lets the namespace-aware validation loop below inspect it.
        config.models = ModelsConfig(aliases={str(k): v for k, v in aliases.items()})
        _settle_model_overrides(data, config)
        listing_file = models_section.get("anthropic_listing_key_file", "")
        if isinstance(listing_file, str):
            config.models.anthropic_listing_key_file = listing_file.strip()
        else:
            report_problem(
                "discarded", ("models", "anthropic_listing_key_file"),
                "[config] models.anthropic_listing_key_file must be a path string; "
                "keeping the default",
            )
        if "enabled" in models_section:
            config.models.enabled = _models_enabled(models_section["enabled"])

    if "experimental" in data:
        exp = data["experimental"]
        if not isinstance(exp, dict):
            report_problem(
                "discarded", ("experimental",),
                "[config] [experimental] must be a table, got %s; ignoring the section",
                type(exp).__name__,
            )
            exp = {}
        feats = exp.get("features", [])
        if not isinstance(feats, list):
            report_problem(
                "discarded", ("experimental", "features"),
                "[config] experimental.features=%s is not a list; ignoring the value "
                "and keeping the default", Value(feats),
            )
            feats = []
        config.experimental = ExperimentalConfig(features=[str(f) for f in feats])
        from .experimental import KNOWN_FEATURES
        for f in config.experimental.features:
            if f not in KNOWN_FEATURES:
                report_problem(
                    "warning", ("experimental", "features"),
                    "[experimental] unknown feature %r — typo or stale flag", f,
                )

    if data.get("default_briefings"):
        report_problem("retired", ("default_briefings",),
                       "default_briefings is migration input only; use istota briefings migrate report/import and All users definitions")
    if "default_briefings" in data:
        # The canonical shared briefing set. Same name/cron/output/blocks shape
        # as ``[[users.X.briefings]]`` — parsed via the shared helper (fail-soft:
        # a bad entry is skipped with a warning inside _parse_briefing_specs).
        raw_defaults = data["default_briefings"]
        if isinstance(raw_defaults, list):
            config.default_briefings = _parse_briefing_specs(raw_defaults)
        else:
            report_problem(
                "discarded", ("default_briefings",),
                "[[default_briefings]] must be a list of tables; ignoring",
            )

    # Module-owned shared briefing blocks. An explicit ``[[briefings.shared_blocks]]``
    # (operator/Ansible) replaces the batteries-included defaults wholesale; an
    # absent key seeds ``DEFAULT_SHARED_BLOCKS``. An explicit empty list opts out.
    briefings_table = data.get("briefings")
    if isinstance(briefings_table, dict) and "shared_blocks" in briefings_table:
        raw_shared = briefings_table["shared_blocks"]
        if isinstance(raw_shared, list):
            config.briefings.shared_blocks = _parse_shared_block_specs(raw_shared)
        else:
            report_problem(
                "discarded", ("briefings", "shared_blocks"),
                "[[briefings.shared_blocks]] must be a list of tables; ignoring",
            )
    else:
        config.briefings.shared_blocks = _parse_shared_block_specs(DEFAULT_SHARED_BLOCKS)

    if "site" in data:
        s = data["site"]
        # The agent-writable static web root was removed (ISSUE-194). A stale
        # block from a pre-removal deploy must not fail load, but the operator
        # needs to know nothing is serving that directory on istota's behalf
        # any more — and that nginx may still be.
        retired = [k for k in ("enabled", "base_path") if k in s] if isinstance(s, dict) else []
        if retired:
            report_problem(
                "retired", ("site", retired[0]) if len(retired) == 1 else ("site",),
                "[site] %s no longer supported and ignored — the agent-writable "
                "static web root was removed as an ungated exfiltration channel. "
                "Remove the key(s); if a web server still serves that directory, "
                "take it down separately.",
                ", ".join(retired),
            )

    if "shared_room_data_policy" in (data.get("rooms") or {}):
        report_problem(
            "retired", ("rooms", "shared_room_data_policy"),
            "[rooms] shared_room_data_policy is no longer supported and is being "
            "ignored. A member's turn in a shared room runs with that member's "
            "full reach, and their personal memory is never loaded there "
            "(ISSUE-576). Remove the key."
        )

    if "tool_harness" in (data.get("brain") or {}):
        report_problem(
            "retired", ("brain", "tool_harness"),
            "[brain] tool_harness is no longer supported and is being ignored. "
            "A claude_code task's tools always run in the tool server under the "
            "sandbox, with the claude CLI outside it. Remove the key."
        )

    if "docker_cli" in (data.get("devbox") or {}):
        report_problem(
            "retired", ("devbox", "docker_cli"),
            "[devbox] docker_cli is no longer supported and is being ignored. "
            "Nothing in istota calls the Docker CLI: `devbox reset` is a "
            "request on the exec transport and the credential proxy identifies "
            "a devbox by its socket. Remove the key."
        )

    if "security" in data:
        sec = data["security"]
        # Two things the walk cannot say. The first is a key that was removed
        # rather than renamed: the framework database is bound into no sandbox
        # for anyone now, so there is no bind left to widen and a file still
        # carrying this needs telling rather than a generic "unrecognised".
        if isinstance(sec, dict) and "sandbox_admin_db_write" in sec:
            report_problem(
                "retired", ("security", "sandbox_admin_db_write"),
                "[security] sandbox_admin_db_write is no longer supported and is "
                "being ignored. The framework database is not bound into the "
                "sandbox at all any more (for admins or anyone else); writes go "
                "through skill CLIs and deferred ops. Remove the key."
            )
        network = sec.get("network") if isinstance(sec, dict) else None
        if isinstance(network, dict) and "private_hosts" in network:
            report_problem(
                "retired", ("security", "network", "private_hosts"),
                "[security.network] private_hosts is no longer read. A host in "
                "extra_hosts, or the host of a configured forge or Nextcloud URL, "
                "may already resolve to a private address. Remove the key."
            )
        # The second is a pair of settings that are each individually valid and
        # wrong together. The credential half leads, because it is the half an
        # operator will not otherwise find out about: `_split_credential_env`
        # removes the secret variables only under the proxy branch in
        # `execute_task`, so with the proxy off they stay in the environment
        # handed to the model — and with the sandbox on there is a real boundary
        # for them to sit inside, which is the opposite of what switching a
        # sandbox on is for. The masked-database half stays because it is what
        # an operator whose skill CLIs have stopped working needs to read; it
        # fails loudly on its own, which is why it does not lead.
        #
        # Both switches off together is a different shape and is deliberately
        # not warned about: the task then runs unconfined as the daemon user, and
        # there is no boundary for an environment variable to cross. See ISSUE-393.
        #
        # "inside the sandbox" is the *requested* flag, not the effective one:
        # `effective_sandboxing` reads false where the bwrap probe fails, which
        # is the shipped Docker stack, and it may not be consulted here because
        # it spawns and this path runs on every CLI invocation. The credential
        # half of the message is true on that shape too — the variables are in
        # the task environment either way — and an operator who asked for a
        # sandbox is the right person to tell. `doctor` is where the difference
        # between asked-for and in-force gets reported: the
        # `security.sandbox_credentials` check says the same thing with the
        # bwrap probe's answer attached (ISSUE-396). It is deliberately not in
        # `CONFIG_LOAD_CHECKS`, so this warning stays the only one on this path
        # rather than being logged a second time by `_validate_forge_clis`.
        if config.security.sandbox_enabled and not config.security.skill_proxy_enabled:
            report_problem(
                "warning", ("security", "skill_proxy_enabled"),
                "[security] sandbox_enabled with skill_proxy_enabled = false: "
                "every configured service credential stays in the task "
                "environment, readable by the model from inside the sandbox "
                "rather than injected per call; and skill CLIs will run inside "
                "the sandbox, where the databases they read are masked out. "
                "Enable the skill proxy, or disable the sandbox for a trusted "
                "single-user checkout."
            )

    # Read off the loaded config rather than off `data`, so it fires whichever
    # of the two keys the file names and whichever it inherits.
    _warn_ro_paths_over_control_tree(config)
    if config.security.credential_broker.enabled and not config.security.sandbox_enabled:
        report_problem(
            "warning", ("security", "credential_broker", "enabled"),
            "Credential broker enabled without sandboxing: values are not contained",
        )
    if config.security.credential_broker.enforce_reveal and not config.security.credential_broker.enabled:
        report_problem(
            "warning", ("security", "credential_broker", "enforce_reveal"),
            "[security.credential_broker] enforce_reveal has no effect while enabled = false",
        )

    config.admin_users = load_admin_users()

    for env_var, section_path, field_name in SECRET_ENV_OVERRIDES:
        val = os.environ.get(env_var)
        if val:
            section = config
            for part in section_path.split("."):
                section = getattr(section, part)
            setattr(section, field_name, val)

    for env_var, path in ENV_OVERRIDES:
        value = _ENV_OVERRIDE_PARSERS[env_var](os.environ.get(env_var, ""))
        if value is _KEEP:
            continue
        section = config
        for part in path[:-1]:
            section = getattr(section, part)
        setattr(section, path[-1], value)

    # After the overrides, so a key path the environment supplies counts.
    _validate_push_content(config.push)
    _validate_push_delivery(config.push)

    # Provider keys are keyed by provider id, so they don't fit the flat table
    # above; the legacy native sources are folded in here too.
    _settle_providers(data, config, os.environ)
    _apply_brain_providers(config)
    # The arr keys are keyed by app, so they don't fit the table either; and an
    # app is only judged complete once its key could have come from here.
    _settle_servarr_apps(data, config, os.environ)

    _apply_default_log_file(config, data)

    if apply_db_overlays:
        # Phase 6: overlay profile fields from the user_profiles table.
        # DB rows replace the matching scalar fields on TOML-loaded UserConfig
        # entries; briefings stay TOML-owned. Users that exist only
        # in the DB (no TOML entry) get a synthesised UserConfig.
        _apply_user_profiles(config)

        # Phase 7a: overlay user_resources rows onto config.users[*].resources.
        # DB rows win over TOML for matching (type, path); distinct (type, path)
        # pairs coexist. Existing call sites (executor merge, webhook_receiver,
        # money/feeds loaders, secrets_store import) keep reading
        # ``config.users[uid].resources`` unchanged.
        _apply_user_resources(config)

        # Modules refactor: absorb credentials from `[[resources]]` blocks for
        # types that have been retired (karakeep base_url, overland.ingest_token,
        # etc.) into the secrets table, then drop those rows from user_resources
        # and from the in-memory ``uc.resources`` lists so the rest of the load
        # cycle sees the post-cleanup state.
        _migrate_obsolete_resources(config)

        # Phase 7b: build config.users[*].briefings from briefing_configs rows.
        # ``check_briefings`` and ``get_briefings_for_user`` read that list.
        from .briefings.group_migrate import preserve_legacy_defaults
        preserve_legacy_defaults(config)
        _apply_user_briefings(config)

        # admin-shared-briefing-blocks: overlay shared_block_configs rows onto
        # config.briefings.shared_blocks. DB wins by name (admin edits survive
        # operator re-runs); ``check_shared_blocks`` reads the table itself on
        # each pass.
        _apply_shared_blocks(config)

    _drop_taken_shared_address(config, read_db=apply_db_overlays)

    # Apply operator role-alias overrides globally so every downstream call
    # to ``brain.resolve_model_name`` / ``brain.resolve_alias`` picks up the
    # operator's mapping. Done last so it sees any TOML edits.
    #
    # Per-entry semantic validation is delegated to the active brain (it
    # knows its own provider alias namespace) so operators see typos
    # surfaced at startup rather than at task time.
    from .brain import make_brain, set_alias_overrides
    from .brain._roles import LEGACY_NAMESPACE, PORTABLE_KEY
    if config.models.aliases:
        _logger = logging.getLogger("istota.config")
        _active_brain = make_brain(config.brain)
        from .brain.claude_code import ClaudeCodeBrain
        _cli_brain = ClaudeCodeBrain()  # the "anthropic"-namespace validator

        def _validator_for(namespace):
            # Pick the brain whose alias table validates this namespace. The
            # legacy flat ("*") is resolved by whichever brain runs the task, so
            # validate it against the active brain (preserves the pre-per-namespace
            # shadow/typo warnings). "anthropic" always validates against the CLI
            # brain even when the active brain is native. Any namespace with no
            # constructible alias-table brain (openai_compat when native isn't the
            # active brain) is skipped — native has no alias table anyway.
            if namespace == LEGACY_NAMESPACE:
                return _active_brain
            if namespace == "anthropic":
                return _cli_brain
            if namespace == _active_brain.model_namespace:
                return _active_brain
            return None

        def _validate_target(name, namespace, model_str):
            if not isinstance(model_str, str) or not model_str.strip():
                return
            brain = _validator_for(namespace)
            if brain is None:
                return
            path = ("models", "aliases", str(name))
            for _msg in brain.validate_alias_override(name, model_str):
                if namespace == LEGACY_NAMESPACE:
                    report_problem("warning", path, "[models.aliases] %s", _msg)
                else:
                    report_problem("warning", path, "[models.aliases] (%s) %s", namespace, _msg)

        for _name, _value in config.models.aliases.items():
            if isinstance(_value, str):
                _validate_target(_name, LEGACY_NAMESPACE, _value)
            elif isinstance(_value, dict):
                for _ns, _target in _value.items():
                    # ``portable = true`` is a reserved flag, not a namespace —
                    # skip it in the validation loop (set_alias_overrides records it).
                    if str(_ns).lower() == PORTABLE_KEY:
                        continue
                    if isinstance(_target, str):
                        _validate_target(_name, str(_ns), _target)
                    elif isinstance(_target, dict):
                        _validate_target(_name, str(_ns), _target.get("model"))
    set_alias_overrides(config.models.aliases)

    # Operator-declared models and per-model overrides (NB-4). Global like the
    # role overrides — every get_model_info consumer (compaction sizing,
    # capability gates, usage pricing) picks them up.
    try:
        _apply_catalogue_layers(config)
    except Exception:  # pragma: no cover - defensive; never fail config load
        logging.getLogger("istota.config").warning(
            "failed to apply the catalogue layers", exc_info=True
        )

    _validate_brain_fallback(config)
    _validate_room_selectable(config)
    _validate_servarr(config)
    _validate_claude_code_brain(config)
    _validate_configured_model_references(config)
    _validate_advisor_model(config)
    _validate_nextcloud_workspace(config)
    _validate_local_login(config)
    _validate_public_hostname(config)
    _validate_sharing_ocm(config)
    _validate_sms(config)
    _validate_whatsapp(config)
    _validate_forge_clis(config)
    _validate_forge_urls(config)

    from .lib.user_ids import user_id_index
    user_id_index(config.users)
    return config


SMS_PROVIDER_NAMES = ("twilio", "telnyx")
_SMS_PROVIDER_FIELDS = {
    "twilio": (
        "account_sid", "auth_token", "api_key_sid", "api_key_secret",
        "messaging_service_sid",
    ),
    "telnyx": ("api_key", "public_key", "messaging_profile_id"),
}


def sms_provider_missing_fields(config: Config, provider: str) -> tuple[str, ...]:
    """Names of blank fields in one provider block."""
    fields = _SMS_PROVIDER_FIELDS.get(provider)
    block = getattr(config.sms, provider, None)
    if fields is None or block is None:
        return ()
    return tuple(name for name in fields if not getattr(block, name, ""))


def sms_provider_has_values(config: Config, provider: str) -> bool:
    """Whether any field in one provider block is populated."""
    fields = _SMS_PROVIDER_FIELDS.get(provider)
    block = getattr(config.sms, provider, None)
    if fields is None or block is None:
        return False
    return any(bool(getattr(block, name, "")) for name in fields)


def sms_webhooks_enabled(config: Config) -> bool:
    """Whether active SMS or a complete callback-only adapter needs routes."""
    if config.sms.enabled:
        return True
    return any(
        sms_provider_has_values(config, provider)
        and not sms_provider_missing_fields(config, provider)
        for provider in SMS_PROVIDER_NAMES
    )


def _is_e164(value: object) -> bool:
    """`user_profiles.is_e164`, imported lazily as this module's other
    `user_profiles` reads are — one rule, not a second copy of the pattern."""
    from .user_profiles import is_e164
    return is_e164(value)


def sms_credential_errors(config: Config) -> list[str]:
    """Return SMS provider blocks that hold some credentials but not all.

    Split out of :func:`sms_config_errors` because credential *presence* is the
    one class of SMS error that :func:`load_config` must not raise on. Under
    ``istota_use_environment_file`` the Ansible role renders an empty
    ``[sms.telnyx]`` on purpose and delivers the values through
    ``/etc/<ns>/secrets.env``, which systemd hands to the units via
    ``EnvironmentFile=`` and which a plain ``command:``/``script:`` task cannot
    read — so the role's own deploy-time tasks saw a config the daemon they
    were provisioning for would have loaded fine, and the ISSUE-058 validator,
    which touches no SMS at all, failed the play. Every other credential in
    ``SECRET_ENV_OVERRIDES`` already behaves this way: absent at load,
    reported by doctor, fatal only at use. `make_provider_registry` skips an
    incomplete provider rather than raising, so the runtime consequence is a
    send recorded ``unconfigured`` — a state the transport already models.
    """
    sms = config.sms
    errors: list[str] = []
    for provider in SMS_PROVIDER_NAMES:
        missing = sms_provider_missing_fields(config, provider)
        if sms_provider_has_values(config, provider) and missing:
            role = "active" if sms.enabled and sms.provider == provider else "inactive"
            errors.append(
                f"{role} {provider} provider block is incomplete; missing "
                + ", ".join(missing)
            )
        elif (
            sms.enabled
            and sms.provider == provider
            and missing
            and not sms_provider_has_values(config, provider)
        ):
            errors.append(
                f"active {provider} provider block is incomplete; missing "
                + ", ".join(missing)
            )
    return errors


def sms_structural_config_errors(config: Config) -> list[str]:
    """Return SMS errors that are facts about ``config.toml`` alone.

    These are what :func:`load_config` raises on: every value here is visible
    to any caller that can read the config file, so no deployment shape can
    make one look absent when it is set.
    """
    sms = config.sms
    errors: list[str] = []

    # Checked whether or not SMS is enabled. `make_provider_registry` raises on
    # an unknown name, and the webhook receiver calls it unconditionally at
    # `reload_config` — so a misspelled provider in a *disabled* block loaded
    # cleanly here and then killed the receiver's lifespan with a ValueError
    # naming something the operator was never warned about.
    if sms.provider not in SMS_PROVIDER_NAMES:
        errors.append(
            "provider must be one of " + ", ".join(SMS_PROVIDER_NAMES)
        )

    if not sms.enabled:
        return errors
    if not sms.service_numbers:
        errors.append("service_numbers must contain at least one E.164 number")
    else:
        invalid = [n for n in sms.service_numbers if not _is_e164(n)]
        if invalid:
            errors.append("every service_numbers entry must be an exact E.164 number")
        if len(set(sms.service_numbers)) != len(sms.service_numbers):
            errors.append("service_numbers must not contain duplicates")
    if not _is_e164(sms.default_sender_number):
        errors.append("default_sender_number must be an exact E.164 number")
    elif sms.default_sender_number not in sms.service_numbers:
        errors.append("default_sender_number must be present in service_numbers")
    if not config.site.link_hostname.strip():
        errors.append("site.hostname is required")
    if not 1 <= sms.max_segments <= 10:
        errors.append("max_segments must be between 1 and 10")
    if not 1 <= sms.request_timeout_seconds <= 30:
        errors.append("request_timeout_seconds must be between 1 and 30")

    return errors


def sms_config_errors(config: Config) -> list[str]:
    """Return every local SMS configuration error, for reporting surfaces.

    Doctor's `sms.` checks are the reader. `load_config` deliberately uses only
    :func:`sms_structural_config_errors`; see :func:`sms_credential_errors`.
    """
    return sms_structural_config_errors(config) + sms_credential_errors(config)


def _validate_nextcloud_workspace(config: Config) -> None:
    """A Nextcloud URL needs a workspace, local or the mount.

    There used to be a third shape, a URL with no workspace, where each file
    operation shelled out to the rclone CLI. Most of the daemon skipped itself
    there and the image never shipped rclone, so it is refused rather than run.
    Keyed on the URL, not on ``storage_is_nextcloud``: that one requires the
    mount path, which fills ``workspace_path`` when it is unset, so a refusal
    keyed on it could never fire.
    """
    if config.nextcloud_enabled and config.workspace_path is None:
        raise ValueError(
            "[nextcloud] url is set but no workspace is configured: set "
            "workspace_path to a local directory, or to the mount of the bot's "
            "Nextcloud files together with workspace_mount_path"
        )


def _validate_local_login(config: Config) -> None:
    """``local_code`` signs in without a password, so it is for the Mac app's VM alone.

    That VM's nginx publishes on the Mac's loopback and its hostname is
    ``localhost:<port>``; the web app answers only at the names this gives
    (`local_login_hosts`). The stack's entrypoint also refuses the method
    under any ingress but ``local``, which a config cannot see.
    """
    if config.web.has_method("local_code") and not local_login_hosts(config.site.hostname):
        raise ValueError(
            '[web] auth "local_code" needs [site] hostname to be localhost:<port>, '
            f"the address the Mac app opens; it is {config.site.hostname!r}"
        )


def _validate_public_hostname(config: Config) -> None:
    """The second name a local install answers at, and what carries it there.

    A name that cannot be used stops the load, since it decides which requests
    are trusted. A tunnel that cannot run costs only the tunnel.
    """
    site = config.site
    if site.public_hostname:
        refusal = public_hostname_refusal(site.public_hostname)
        if refusal:
            raise ValueError(f"[site] public_hostname is {site.public_hostname!r}: {refusal}")
        if not is_loopback_hostname(site.hostname):
            raise ValueError(
                "[site] public_hostname is for an install whose [site] hostname is "
                f"localhost:<port>; this one is served at its own address already ({site.hostname!r})"
            )
        site.public_hostname = site.public_hostname.lower()
    if site.tunnel and site.tunnel not in SITE_TUNNELS:
        report_problem(
            "discarded", ("site", "tunnel"),
            "[site] tunnel must be one of %s or empty; ignoring %r", ", ".join(SITE_TUNNELS), site.tunnel,
        )
        site.tunnel = ""
    if site.tunnel and not site.public_hostname:
        report_problem(
            "discarded", ("site", "tunnel"),
            "[site] tunnel is set with no public_hostname for it to serve; ignoring it",
        )
        site.tunnel = ""


def _validate_sharing_ocm(config: Config) -> None:
    """OCM is served on the site's link name, so not on the operator's Nextcloud host.

    A proxied install sharing a hostname with the Nextcloud it fronts would
    put istota's ``/ocm/`` and ``<user>@<host>`` ids over Nextcloud's own.
    Hosts are compared without scheme, port or path.
    """
    if not config.sharing.ocm.enabled or not config.nextcloud.url or not config.site.link_hostname:
        return
    site_host = urlsplit(f"//{config.site.link_hostname.strip()}").hostname
    nextcloud_host = urlsplit(config.nextcloud.url.strip()).hostname
    if site_host and site_host == nextcloud_host:
        raise ValueError(
            f"[sharing.ocm] enabled needs [site] {'public_hostname' if config.site.public_hostname else 'hostname'} "
            "to be a host of istota's own; "
            f"it is the host of [nextcloud] url ({site_host!r}), whose OCM it would shadow"
        )


def _validate_sms(config: Config) -> None:
    errors = sms_structural_config_errors(config)
    if errors:
        raise ValueError("Invalid SMS configuration: " + "; ".join(errors))


WHATSAPP_BILLING_POLICIES = ("free_guard", "allow_paid")
WHATSAPP_FREE_GUARD_MAX_ATTEMPTS = 1000
"""Headroom below Meta's announced 1,000 free service messages per business
phone number per month. The cap bounds istota's own *attempts*; it cannot see a
send made from a coexistence client or another application, so it is
conservative rather than a reproduction of Meta's invoice."""

_WHATSAPP_META_ID_RE = re.compile(r"^[0-9]{1,32}$")
# `v25` and `v25.0` both. The Graph API's own versions carry a minor component
# (PyWa 4.4 pins `25.0`), so requiring a bare integer would refuse every real
# version string; the `v` prefix is what the spec asks for and is kept.
_WHATSAPP_GRAPH_VERSION_RE = re.compile(r"^v[0-9]+(\.[0-9]+)?$")
# Meta template names are lowercase letters, digits and underscores.
_WHATSAPP_TEMPLATE_NAME_RE = re.compile(r"^[a-z0-9_]{1,512}$")
# `en`, `en_US`, `zh_HK`, `fil`. Deliberately loose: Meta adds locales, and a
# refusal here would block an approved template for a spelling we had not seen.
_WHATSAPP_TEMPLATE_LANGUAGE_RE = re.compile(r"^[a-z]{2,3}([_-][A-Za-z0-9]{2,8})?$")

WHATSAPP_CREDENTIAL_FIELDS = ("access_token", "app_secret", "verify_token")

WHATSAPP_PROVIDER_NAMES = ("baileys", "whatsapp_cloud")
"""The adapters `transport/whatsapp/providers/` can build.

Ordered as the SMS tuple is — the order decides nothing, since
`make_provider_registry` reads `whatsapp.provider` for the active one and
treats the rest alike, but a stable order keeps a registry's `names()` worth
asserting on.

`whatsapp_cloud` rather than `whatsapp`, so the surface keeps the plain name
and no adapter claims it — the arrangement `sms` already has with `twilio` and
`telnyx`.
"""

_WHATSAPP_PROVIDER_FIELDS: dict[str, tuple[str, ...]] = {
    # Not `waba_id` / `phone_number_id`, which are structural: this map answers
    # "what would this adapter have to hold to authenticate", and those two are
    # already refused at load when the transport is enabled.
    "whatsapp_cloud": WHATSAPP_CREDENTIAL_FIELDS,
    # Deliberately empty, and deliberately not a defaulted field standing in
    # for one. A Baileys deployment's credential is a paired session on disk,
    # so there is nothing in `config.toml` whose presence or absence answers
    # anything about it. An entry added here that is *always* populated — a
    # defaulted session directory, say — would make the provider look
    # configured on every deployment and so be kept as a callback-only adapter
    # on a Cloud one, which is a build for a callback it can never receive.
    "baileys": (),
}

_WHATSAPP_PROVIDER_BLOCKS: dict[str, str] = {
    "whatsapp_cloud": "cloud",
    "baileys": "baileys",
}
"""Which field of ``WhatsAppConfig`` holds each adapter's own settings.

A table rather than a rule, because the two names differ by an accident of what
each adapter is called: the surface is `whatsapp`, so the Meta adapter had to be
`whatsapp_cloud` to leave the plain name alone, while the block under it has no
such neighbour to avoid and stays `cloud`. Deriving one from the other by
stripping a prefix would read as a convention and hold only until the third
adapter. `tests/test_whatsapp_providers.py` requires an entry per provider name.
"""


def _whatsapp_provider_block(config: Config, provider: str) -> object | None:
    """Where one provider's own fields live, or ``None`` if there is no block.

    One nested block per adapter since the config nesting landed, which is what
    this function was written to absorb — its callers ask about fields by name
    and never learn which table they came out of.

    An absent block is a different answer from an unknown provider, which is
    why this does not also fold in the name check: a caller asked about a
    provider that should have a block and has none reports every field it
    declares missing, rather than reporting nothing missing.
    """
    whatsapp = getattr(config, "whatsapp", None)
    attribute = _WHATSAPP_PROVIDER_BLOCKS.get(provider)
    if whatsapp is None or attribute is None:
        return None
    return getattr(whatsapp, attribute, None)


def whatsapp_provider_missing_fields(config: Config, provider: str) -> tuple[str, ...]:
    """Names of the blank fields in one provider block.

    The value is never read, only its emptiness — a caller rendering this into
    a log or a check result must be able to name the gap without holding the
    credential.
    """
    fields = _WHATSAPP_PROVIDER_FIELDS.get(provider)
    if fields is None:
        return ()
    block = _whatsapp_provider_block(config, provider)
    if block is None:
        # Fail closed. The comprehension this replaced read `getattr(None, …)`
        # as three blanks and named all three, and a credential report that
        # answers "nothing is missing" about a block that does not exist reads
        # as fully configured. Unreachable while both callers dereference
        # `config.whatsapp.enabled` first, and the wrong direction to be
        # careless in regardless.
        return fields
    return tuple(
        name for name in fields
        if not str(getattr(block, name, "") or "").strip()
    )


def whatsapp_provider_has_values(config: Config, provider: str) -> bool:
    """Whether any field in one provider block is populated.

    False for a provider that declares no fields, which is the honest answer
    and not the one that makes `make_provider_registry`'s loop convenient —
    see the split gate there.
    """
    fields = _WHATSAPP_PROVIDER_FIELDS.get(provider)
    block = _whatsapp_provider_block(config, provider)
    if not fields or block is None:
        return False
    return any(
        str(getattr(block, name, "") or "").strip() for name in fields
    )


WHATSAPP_WEBHOOK_PROVIDERS = frozenset({"whatsapp_cloud"})
"""The adapters that receive over an HTTP callback rather than their own
transport.

The route-mount half of ``WhatsAppProviderAdapter.parse_webhook is not None``,
kept here because the three readers outside this process cannot ask an adapter:
``serve._maybe_mount_webhooks`` could, but the Ansible role's "Resolve webhook
receiver need" and the ``whatsapp`` compose profile read the config file and
nothing else. A name set rather than a comparison, so an adapter that later
arrives with a webhook of its own is one entry.
"""


def whatsapp_webhooks_enabled(config: Config) -> bool:
    """Whether a process has to serve ``/webhooks/whatsapp``.

    The sibling of :func:`sms_webhooks_enabled`, and deliberately the simpler
    of the two. SMS keeps its routes mounted while *disabled* whenever a
    complete inactive provider block remains, so a delivery callback for a
    message sent before a provider switch still authenticates. Both WhatsApp
    handlers refuse every request while ``enabled`` is false — so mounting
    them on a disabled deployment would answer 403 where the absence answers
    404, and would keep no late callback alive. Turning the block off is
    turning the account off.

    That rule survived this surface gaining adapters, and the reasoning had to
    be restated because the version it replaces rested on there being only
    one. ``WhatsAppProviderRegistry.callback_only_names`` is the SMS registry's
    shape and does list every built adapter on a disabled deployment; it is an
    answer about credentials a switched-away deployment still holds, and is
    not a mount decision. This function stays the only mount gate, and the
    four places that must agree on it are unchanged.

    **The selected provider is the second half, and it is not the
    callback-only list.** ``/webhooks/whatsapp`` is Meta's signed callback and
    nothing else answers there, so a deployment that selected an adapter
    receiving over its own transport must not serve it — an unanswerable route
    on a public hostname is a surface with no purpose. The test is the
    *active* provider being one that has a webhook at all
    (``WHATSAPP_WEBHOOK_PROVIDERS``), deliberately not "some built adapter has
    one": that second reading is ``callback_only_names`` and would keep Meta's
    route alive on a deployment that switched away from Cloud, which is the SMS
    rule this surface does not follow. Today's only implemented provider is
    ``whatsapp_cloud``, and it stays the answer for a deployment configured for
    Meta whether or not its file names a provider.

    Named rather than inlined because four places have to agree on it: this
    process gate, ``serve._maybe_mount_webhooks``, the Ansible role's
    ``Resolve webhook receiver need``, and the compose profile. **Three of the
    four express the provider half; the fourth cannot, and is split in two
    instead.** Both generators render ``provider`` when the operator names one,
    and the role's condition reads it — as a refusal of ``baileys`` rather than
    a requirement of ``whatsapp_cloud``, because an unnamed provider is resolved
    from the Meta values by :func:`_migrate_whatsapp_flat` and reproducing that
    rule in Jinja would be a second copy of it, going stale against this module
    with nothing to say so. Conservative in the direction that matters: the
    ambiguous case provisions a receiver nothing may call, never drops one a
    Cloud deployment needs, and this function is still what decides whether the
    routes serve.

    A compose profile is a static name and can read no config at all, so there
    is one per adapter — ``whatsapp`` starts the webhook receiver and
    ``whatsapp-baileys`` starts the sidecar — and the operator names the one
    matching the provider they set. That is the residual: nothing stops a stack
    selecting both, which costs a receiver whose two handlers 404 everything.
    """
    return bool(
        config.whatsapp.enabled
        and config.whatsapp.provider in WHATSAPP_WEBHOOK_PROVIDERS
    )


def whatsapp_missing_credentials(config: Config) -> tuple[str, ...]:
    """Names of the blank Meta secrets.

    The Cloud adapter's arm of :func:`whatsapp_provider_missing_fields`, under
    the name its callers already use. Delegated rather than restated: the two
    would be the same three fields read the same way, and a second copy is
    where the blank-versus-whitespace rule starts to differ between the
    registry's gate and doctor's report.
    """
    return whatsapp_provider_missing_fields(config, "whatsapp_cloud")


def whatsapp_credential_errors(config: Config) -> list[str]:
    """Report the credentials the *active* adapter needs and has not got.

    Presence is deliberately not a load-time error, for exactly the reason
    :func:`sms_credential_errors` gives: under ``istota_use_environment_file``
    the Ansible role renders these empty on purpose and delivers them through
    ``/etc/<ns>/secrets.env``, which systemd hands to the units and which a
    plain ``command:``/``script:`` task cannot read — so raising here fails the
    play on a config the daemon it is provisioning for would load fine. Doctor
    is the reporting surface, and the transport refuses to start without the
    app secret at use time.

    **Per provider, not per surface, and that is a correctness rule rather than
    a tidiness one.** ``outbound._gate`` records ``unconfigured`` whenever this
    returns anything, so while it named Meta's three secrets unconditionally a
    Baileys deployment — which declares no credential in the file at all, its
    own being the paired session on disk — would have had every send refused
    for want of a token belonging to an adapter it does not run.
    """
    if not config.whatsapp.enabled:
        return []
    missing = whatsapp_provider_missing_fields(config, config.whatsapp.provider)
    if not missing:
        return []
    return ["missing credentials: " + ", ".join(missing)]


def _whatsapp_cloud_structural_errors(config: Config) -> list[str]:
    """The Cloud adapter's own structural errors.

    Reached only where ``provider = "whatsapp_cloud"``, which is what lets a
    Baileys deployment leave every Meta field blank — the whole point of the
    per-provider split. Inside that branch the enabled/disabled line is drawn
    exactly where it was before the split, so a Cloud deployment's load is
    unchanged in both directions.
    """
    cloud = config.whatsapp.cloud
    errors: list[str] = []

    # Checked whether or not the transport is enabled — but only once this
    # provider is the selected one, which is the narrowing the split brought
    # and is not what this comment used to say. Within Cloud the reason is the
    # `sms.provider` precedent: a misspelling in a disabled block otherwise
    # loads cleanly and then decides, at the first send on the day someone
    # enables it, whether money may be spent. Under Baileys nothing reads it,
    # and the switch back to Cloud is where the same file stops loading.
    if cloud.billing_policy not in WHATSAPP_BILLING_POLICIES:
        errors.append(
            "billing_policy must be one of " + ", ".join(WHATSAPP_BILLING_POLICIES)
        )
    if cloud.graph_api_version and not _WHATSAPP_GRAPH_VERSION_RE.fullmatch(
        cloud.graph_api_version
    ):
        errors.append(
            "graph_api_version must be empty (the installed PyWa release's "
            "pin) or a v-prefixed Graph API version such as v23.0"
        )

    template = cloud.proactive_template
    if template.enabled:
        if cloud.billing_policy != "allow_paid":
            errors.append(
                'proactive_template.enabled requires billing_policy = "allow_paid"'
            )
        if not _WHATSAPP_TEMPLATE_NAME_RE.fullmatch(template.name):
            errors.append(
                "proactive_template.name must be a Meta template name "
                "(lowercase letters, digits and underscores)"
            )
        if not _WHATSAPP_TEMPLATE_LANGUAGE_RE.fullmatch(template.language):
            errors.append(
                "proactive_template.language must be an exact Meta language "
                "code such as en_US"
            )

    if not config.whatsapp.enabled:
        return errors

    if not _WHATSAPP_META_ID_RE.fullmatch(cloud.waba_id):
        errors.append("waba_id must be the decimal WABA id from the Meta app")
    if not _WHATSAPP_META_ID_RE.fullmatch(cloud.phone_number_id):
        errors.append(
            "phone_number_id must be the decimal business phone number id "
            "from the Meta app, not the phone number itself"
        )
    if not _is_e164(config.whatsapp.business_phone_number):
        errors.append("business_phone_number must be an exact E.164 number")
    if not is_valid_timezone(cloud.business_timezone):
        errors.append("business_timezone must be a valid IANA timezone name")
    if not 1 <= cloud.request_timeout_seconds <= 30:
        errors.append("request_timeout_seconds must be between 1 and 30")

    limit = cloud.monthly_service_attempt_limit
    if cloud.billing_policy == "free_guard":
        if not 1 <= limit <= WHATSAPP_FREE_GUARD_MAX_ATTEMPTS:
            errors.append(
                "monthly_service_attempt_limit must be between 1 and "
                f"{WHATSAPP_FREE_GUARD_MAX_ATTEMPTS} under free_guard"
            )
    elif limit < 0:
        errors.append(
            "monthly_service_attempt_limit must be 0 (unlimited) or positive"
        )

    return errors


def _whatsapp_baileys_structural_errors(config: Config) -> list[str]:
    """The Baileys adapter's own structural errors — nearly none, by design.

    A paired WhatsApp Web session carries its own number, its own credential
    and no account object, so there is nothing in ``config.toml`` a deployment
    is *required* to write. ``business_phone_number`` is therefore checked for
    shape when it is set and not demanded when it is not — the reverse of the
    Cloud arm, where the whole account is configured by hand and an absent
    number is a deployment that cannot work.

    **Gated on ``enabled``, like the number check it mirrors.** Without that
    gate this arm tightened the load for a config nobody had changed: a
    *disabled* block with a placeholder number is an ordinary hand-written
    shape, it resolves to this provider by default, and it used to load
    because the Cloud arm returns before its own ``_is_e164`` call when the
    transport is off. A stage whose claim is that the old shape keeps working
    must not fail a load that used to succeed — and this raises in the daemon,
    the web app, the webhook receiver, every CLI invocation and every
    host-side skill CLI spawn alike.
    """
    if not config.whatsapp.enabled:
        return []
    number = config.whatsapp.business_phone_number
    if number and not _is_e164(number):
        return ["business_phone_number must be an exact E.164 number"]
    return []


_WHATSAPP_PROVIDER_VALIDATORS: dict[str, Callable[[Config], list[str]]] = {
    "whatsapp_cloud": _whatsapp_cloud_structural_errors,
    "baileys": _whatsapp_baileys_structural_errors,
}


def whatsapp_structural_config_errors(config: Config) -> list[str]:
    """Return the WhatsApp errors that are facts about ``config.toml`` alone.

    These are what :func:`load_config` raises on: every value here is visible
    to any caller that can read the config file, so no deployment shape can
    make one look absent when it is set.

    **Only the selected adapter's arm runs**, which is the half of the split
    worth stating: every Meta rule used to run on every deployment, so
    ``provider = "baileys"`` with the block enabled failed the load naming
    ``waba_id`` — an error about an account the deployment deliberately has
    not got. The cost is that a Cloud rule now goes unchecked until a
    deployment selects Cloud; that is loud rather than quiet, since the switch
    is the moment the same file stops loading, and it is the only reading
    under which the two adapters can share one block.
    """
    whatsapp = config.whatsapp

    # Checked whether or not the transport is enabled, exactly as `sms.provider`
    # is and for the same reason: `make_provider_registry` raises on an unknown
    # name, and a process that builds one at startup would die naming something
    # the operator was never warned about.
    if whatsapp.provider not in WHATSAPP_PROVIDER_NAMES:
        return ["provider must be one of " + ", ".join(WHATSAPP_PROVIDER_NAMES)]

    validator = _WHATSAPP_PROVIDER_VALIDATORS.get(whatsapp.provider)
    if validator is None:
        # A name in the tuple with no validator behind it. Unreachable while a
        # test holds the two in step, and reported rather than passed silently:
        # the alternative is a provider whose whole config goes unchecked.
        return [f"provider {whatsapp.provider!r} has no structural validation"]
    return validator(config)


def whatsapp_config_errors(config: Config) -> list[str]:
    """Every local WhatsApp configuration error, for reporting surfaces.

    Doctor's ``whatsapp.`` check is the reader. ``load_config`` deliberately
    uses only :func:`whatsapp_structural_config_errors`; see
    :func:`whatsapp_credential_errors`.
    """
    return whatsapp_structural_config_errors(config) + whatsapp_credential_errors(config)


def _validate_whatsapp(config: Config) -> None:
    errors = whatsapp_structural_config_errors(config)
    if errors:
        raise ValueError("Invalid WhatsApp configuration: " + "; ".join(errors))


def forge_url_errors(config: "Config") -> list[str]:
    """Structural errors in the forges' `developer.<forge>_url` (ISSUE-620).

    Each reaches the sandbox verbatim, through `forge-policy.json` and the
    manifest's `<FORGE>_URL`, so userinfo in one is a credential every task
    with the developer skill can read. Checked whether or not the skill is
    enabled. Each error names the key, never the value.

    An http(s) scheme and a host are required as well, because without the
    `//` authority `urlsplit` puts `oauth2:<token>@host` in the path, where
    the `@` test cannot see it. No consumer works without both, so this
    refuses nothing that connects today.
    """
    errors: list[str] = []
    for forge in FORGES:
        key, token_key = f"{forge.name}_url", f"developer.{forge.name}_token"
        url = getattr(config.developer, key, "")
        if not url:
            continue
        try:
            parts = urlsplit(url)
            hostname = parts.hostname
            parts.port  # raises on an out-of-range or non-numeric port
        except ValueError:
            errors.append(f"developer.{key} is not a parseable URL")
            continue
        if "@" in parts.netloc:
            settable = token_key not in _NOT_CONFIGURATION
            place = token_key if settable else "a Git account in Settings > Connections"
            errors.append(
                f"developer.{key} must not carry userinfo; put the credential "
                f"in {place} and rotate it"
            )
        elif parts.scheme not in ("http", "https") or not hostname:
            errors.append(f"developer.{key} must be an http(s) URL with a host")
    return errors


def _validate_forge_urls(config: "Config") -> None:
    errors = forge_url_errors(config)
    if errors:
        raise ValueError("Invalid developer configuration: " + "; ".join(errors))


CONFIG_LOAD_CHECKS = (
    "developer.forge_binaries",
    "developer.forge_policy",
    "security.skill_proxy",
)
"""The doctor checks that run inside every ``load_config``.

Named here rather than written inline in :func:`_validate_forge_clis` because
this tuple *is* the config-load hot path, and the property that it stays cheap
needs something to point at. ``load_config`` runs in the daemon, the web app,
the webhook receiver, every CLI invocation, and every host-side skill CLI
subprocess the skill proxy spawns *per call*, so a heavy import reached from
one of these checks is paid on all of them.
``tests/test_doctor.py::TestConfigLoadPathStaysCheap`` asserts against this
tuple in a fresh interpreter.

Deliberately not ``("developer.", "security.")`` or any other prefix, and the
seven ``developer.*`` checks it leaves out are left out for two different reasons.
``repos_layout`` reaches ``istota.executor`` — and through it several
skills — for a path derivation, and ``container`` opens a socket per user;
both are correct as they stand, because they run from the ``doctor`` CLI, the
daemon's boot run and the hourly sweep, none of which is a hot path and all of
which have ``executor`` loaded anyway. The remaining five are excluded for the
repetition reason :func:`_validate_forge_clis` gives below: this path runs per
skill-CLI call, so a warning from it repeats for as long as the condition holds.
"""


def _validate_forge_clis(config: "Config") -> None:
    """Warn about a forge CLI setup that will only fail later, and worse.

    Reduced to a call into :mod:`istota.doctor` so there is one implementation
    of each of these facts. The checks themselves, their gating and their
    wording all live there; this is the config-load-time delivery of them.

    ``probe=False`` is load-bearing and not a tuning knob. This runs inside
    every ``load_config`` — the daemon, the web app, the webhook receiver, every
    CLI invocation, and every host-side skill CLI the skill proxy spawns *per
    call*. The work it replaced was ``os.path.exists``, which is free; five
    ``--version`` spawns per skill-CLI invocation would not be.

    The selection is today's warning set **minus the stale-path case**, and
    deliberately no more. The registry has grown four checks this path does not
    deliver (config drift, wrapper shadowing, version skew, proxy
    resolvability), because this runs once per process for the daemon but once
    per *call* for a skill CLI: a warning from here repeats for as long as the
    condition holds, while the same warning from the boot run and the hourly
    sweep is said once and alerted on.

    The narrowing that is a real behaviour change, stated plainly: the old code
    warned whenever the *configured* path did not exist, checking it directly.
    ``check_forge_binaries`` instead asks ``_resolve_real_bin`` what will
    actually be exec'd, so a deployment whose ``config.toml`` names a stale path
    while resolution successfully falls back — the ``30bb7c83`` shape — no
    longer warns here. It has not stopped being reported: that is precisely what
    ``developer.forge_config_drift`` says, and drift is a post-boot condition by
    nature (the auto-update cron changes what is installed under a config the
    daemon already loaded), so the interval sweep is where it belongs.

    The skill-proxy posture warning and the new resolvability check share one
    registry entry, so that pair is split by result name rather than by prefix:
    ``only=`` filters on registry names, and a sub-result's name is not one.
    """
    from .doctor import FAIL, WARN, run_checks

    _logger = logging.getLogger("istota.config")
    try:
        results = run_checks(config, only=CONFIG_LOAD_CHECKS, probe=False)
    except Exception:  # pragma: no cover - never fail config load over a warning
        _logger.warning("forge CLI validation failed", exc_info=True)
        return

    for result in results:
        if result.name == "security.skill_proxy":
            continue  # resolvability: boot path and interval sweep only, see above
        if result.status in (WARN, FAIL):
            # No literal namespace prefix: `result.name` already carries one,
            # and not every result reaching here is a `developer.*` one — the
            # skill-proxy posture warning is a `security.*` check. A check name
            # is not a config key, so the problem is placed on its section.
            report_problem(
                "warning", (result.name.split(".", 1)[0],),
                "%s: %s%s",
                result.name,
                result.detail,
                f" — {result.remedy}" if result.remedy else "",
            )


# Anthropic-namespace brain kinds — the only ones the advisor tool can ever
# reach (it's an Anthropic Messages beta tool with no wire over openai_compat).
_ANTHROPIC_BRAIN_KINDS = frozenset({"claude_code"})


def _validate_configured_model_references(config: "Config") -> None:
    """Warn about CLI defaults that cannot resolve in the Anthropic namespace."""
    from .brain.claude_code import ClaudeCodeBrain

    brain = ClaudeCodeBrain()
    for block, model in (
        ("brain.claude_code", config.brain.claude_code.model),
    ):
        if model and not brain.is_valid_model_reference(model):
            report_problem(
                "warning", (*block.split("."), "model"),
                "[%s] invalid model reference %r", block, model,
            )


def _validate_advisor_model(config: "Config") -> None:
    """Warn-and-ignore checks for ``[brain.claude_code] advisor_model`` — never fails load, matching
    ``[models]``. Three independent traps, each a WARNING only:

    1. A ``:effort`` modifier — the CLI's ``--advisor`` flag takes no effort,
       so it's silently dropped at resolution time (``resolve_model_name``).
    2. Set under a non-anthropic ``brain.kind`` (``native``) — the advisor tool
       can never run for this task. The executor only ever resolves `advisor`
       for the *primary* brain when its namespace is anthropic; a configured
       fallback brain doesn't change that (`_run_fallback` only ever *drops* an
       inherited advisor crossing into native, it never adds one crossing back
       out), so this warns regardless of `fallback`.
    3. A value that resolves to no concrete model (the ``"default"`` alias:
       ``DEFAULT_ALIASES["default"] = (None, None)``) — the CLI hard-errors on
       ``--advisor default`` rather than degrading, so this is worth flagging
       before the first task hits it.
    """
    raw = (config.brain.claude_code.advisor_model or "").strip()
    if not raw:
        return
    path = ("brain", "claude_code", "advisor_model")

    from .brain._aliases import split_effort

    base, suffix_effort = split_effort(raw)
    if suffix_effort:
        report_problem(
            "warning", path,
            "advisor_model=%r carries a :%s effort modifier; the --advisor CLI "
            "flag takes no effort, so it is dropped at resolution time",
            raw, suffix_effort,
        )

    if config.brain.kind not in _ANTHROPIC_BRAIN_KINDS:
        report_problem(
            "warning", path,
            "advisor_model=%r is set but brain.kind=%r is not an anthropic-"
            "namespace brain; the advisor tool is Anthropic-only and will "
            "never run for this task",
            raw, config.brain.kind,
        )

    from .brain.claude_code import ClaudeCodeBrain

    brain = ClaudeCodeBrain()
    pair = brain.resolve_alias(base)
    if not brain.is_valid_model_reference(base):
        report_problem("warning", path, "advisor_model=%r is an invalid model reference", raw)
    if pair is not None and pair[0] is None:
        report_problem(
            "warning", path,
            "advisor_model=%r resolves to no concrete model (e.g. the "
            '"default" alias); the CLI will reject it as an --advisor value',
            raw,
        )


def _fallback_scoped_kinds(config: "Config") -> set[str]:
    """The brain kinds ``[brain] fallback`` still governs.

    ``kind`` plus the ``source_type_overrides`` targets, minus any target
    ``resolve_brain_kind`` would log and ignore — an override naming a kind that
    does not exist runs on ``kind``, so it must not count as a second brain.

    This is **not** every kind a task can run under, which is
    ``brain.reachable_brain_kinds``: a room may pin any kind in
    ``[brain] room_selectable``, and those are deliberately absent here. An
    admitted room override clears ``fallback``, so a pinned room has no failover
    — counting those kinds would keep a fallback alive that no task could use.
    """
    from .brain import KNOWN_BRAIN_KINDS

    overrides = (config.brain.source_type_overrides or {}).values()
    return {config.brain.kind} | {v for v in overrides if v in KNOWN_BRAIN_KINDS}


def _validate_brain_fallback(config: "Config") -> None:
    """Neutralize a misconfigured ``[brain] fallback`` so it can't wedge tasks.

    Two guards, each logs one WARNING and blanks ``fallback``, which since
    ISSUE-362 means what it says — no failover, whatever the primary kind:
    1. Unknown kind — ``fallback`` not in ``KNOWN_BRAIN_KINDS``.
    2. Self-fallback — the configured fallback is the *only* kind the deployment
       runs, so no task could benefit. Deliberately not the bare
       ``fallback == kind`` comparison it used to be: a ``source_type_overrides``
       entry routing to another kind makes the same value a real target for those
       tasks. The per-task half of the rule lives
       in ``brain._fallback.effective_fallback_kind``, which sees the resolved
       config and returns None where the fallback equals its kind.
    """
    from .brain import KNOWN_BRAIN_KINDS

    fb = (config.brain.fallback or "").strip()
    if fb and fb not in KNOWN_BRAIN_KINDS:
        report_problem(
            "discarded", ("brain", "fallback"),
            "[brain] fallback=%r is not a known brain kind %s; disabling fallback",
            fb, sorted(KNOWN_BRAIN_KINDS),
        )
        config.brain.fallback = ""
    elif fb and _fallback_scoped_kinds(config) == {fb}:
        # Only where *nothing* the deployment can run would benefit. A
        # `source_type_overrides` entry routing to another kind makes this a real
        # target for those tasks even though it equals `kind`, and blanking it
        # here would take that away with no way to express it — the resolved
        # config is the only thing that can tell the two apart, which is why
        # `effective_fallback_kind` carries the per-task half of this rule.
        # A warning rather than a discard: a self-fallback could never fire,
        # so blanking it changes nothing a task would see.
        report_problem(
            "warning", ("brain", "fallback"),
            "[brain] fallback=%r is the only brain kind this deployment runs; a "
            "self-fallback can't help — disabling it",
            fb,
        )
        config.brain.fallback = ""


def _warn_malformed_private_hosts(hosts) -> None:
    """Warn about a ``[private_hosts]`` host that can match nothing.

    Left in place rather than dropped: it already grants nothing, and the admin
    config view should show what the operator wrote.
    """
    malformed = [
        host for host in hosts
        if not re.match(PRIVATE_HOST_PATTERN, host.strip()) and not is_wildcard_host(host)
    ]
    if malformed:
        report_problem(
            "warning", ("private_hosts",),
            "[private_hosts] host %s is not a bare host name, an IP address or a "
            "wildcard, so it lifts the private-address refusal for nothing (write "
            "the host alone, with no scheme, port or path; a wildcard is *. and a "
            "domain of at least two labels, as in *.example.internal)",
            ", ".join(repr(host) for host in malformed),
        )


def _warn_browser_wildcards(grants: dict[str, list[str]]) -> None:
    """Warn about a browser wildcard that the firewall opens nothing for.

    The browser's proxy reads the wildcard. The firewall outside it opens only
    addresses, which it cannot look up from a wildcard, so an address or a name
    below the wildcard has to be granted as well.
    """
    browser = [host.strip() for host, consumers in grants.items() if "browser" in consumers]
    exact = [host for host in browser if not is_wildcard_host(host)]
    if any("/" not in host and _ipv4_interface(host) for host in exact):
        return
    closed = [
        host for host in browser
        if is_wildcard_host(host) and not any(is_listed(name, [host]) for name in exact)
    ]
    if closed:
        report_problem(
            "warning", ("private_hosts",),
            "[private_hosts] %s is granted to the browser with no address beside it, so the "
            "firewall still blocks the sites; add the IPv4 address of each server they are "
            'on, as in "10.0.0.5" = ["browser"]',
            ", ".join(repr(host) for host in closed),
        )


def _validate_servarr(config: "Config") -> None:
    """Warn about `[servarr]` values the skill will ignore or cannot use.

    Warnings only, never a refusal to start: an unknown app is ignored, a
    default that does not apply to its app is never read, and an unknown
    requester is a user who simply never calls the skill.
    """
    servarr = config.servarr

    for name in servarr.apps:
        if name in SERVARR_APPS:
            continue
        if name in SERVARR_RESERVED_APPS:
            report_problem(
                "warning", ("servarr", "apps", name),
                "[servarr.apps.%s] is reserved and not supported yet; the skill ignores it",
                name,
            )
        else:
            report_problem(
                "warning", ("servarr", "apps", name),
                "[servarr.apps.%s] is not an app the skill knows (%s); it is ignored",
                name, ", ".join(SERVARR_APPS),
            )

    for name, table in servarr.defaults.items():
        if name not in SERVARR_APPS:
            report_problem(
                "warning", ("servarr", "defaults", name),
                "[servarr.defaults.%s] is not an app the skill knows (%s); it is ignored",
                name, ", ".join(SERVARR_APPS),
            )
            continue
        if not isinstance(table, dict):
            report_problem(
                "warning", ("servarr", "defaults", name),
                "[servarr.defaults.%s] must be a table; it is ignored", name,
            )
            continue
        allowed = SERVARR_DEFAULT_FIELDS[name]
        for field_name, value in table.items():
            path = ("servarr", "defaults", name, str(field_name))
            if field_name not in allowed:
                report_problem(
                    "warning", path,
                    "[servarr.defaults.%s] %s does not apply to %s (it takes %s); it is ignored",
                    name, field_name, name, ", ".join(allowed) or "nothing",
                )
            elif not isinstance(value, str) or not value.strip():
                report_problem(
                    "warning", path,
                    "[servarr.defaults.%s] %s must be a non-empty string; it is ignored",
                    name, field_name,
                )

    # Only when the document names users: with every user in the database and
    # overlays off, an empty `users` says nothing about who exists.
    if config.users and servarr.requesters:
        known = {user_id.casefold() for user_id in config.users}
        unknown = [r for r in servarr.requesters if str(r).casefold() not in known]
        if unknown:
            report_problem(
                "warning", ("servarr", "requesters"),
                "[servarr] requesters %s are not configured users; they get nothing",
                ", ".join(repr(r) for r in unknown),
            )

    if any(name in SERVARR_APPS for name in servarr.apps):
        _warn_servarr_release_timeout(config)


def _warn_servarr_release_timeout(config: "Config") -> None:
    """A release search must leave a minute of the skill's own budget.

    The proxy kills a skill CLI at its timeout and returns nothing it built, so
    a release search that can run to the ceiling loses the whole answer.
    """
    # Deferred: only an install with an arr stack pays for the import.
    from istota.sandbox.skill_proxy import resolve_skill_timeout

    security = config.security
    try:
        ceiling = resolve_skill_timeout(
            security.skill_proxy_timeout, security.skill_proxy_timeouts, "servarr",
            security.skill_client_wait_seconds,
        )
    except Exception:  # noqa: BLE001 — a malformed security setting warns elsewhere
        return
    release = config.servarr.release_search_timeout_seconds
    if release > ceiling - 60:
        report_problem(
            "warning", ("servarr", "release_search_timeout_seconds"),
            "[servarr] release_search_timeout_seconds=%s leaves less than 60s of the "
            "servarr skill's %ss timeout; a slow release search will be cut short "
            "(lower it, or raise security.skill_proxy_timeouts.servarr)",
            release, ceiling,
        )


def _validate_room_selectable(config: "Config") -> None:
    """Warn about a ``[brain] room_selectable`` entry no brain answers to.

    The entry is left on the field rather than corrected, unlike
    ``_validate_brain_fallback``'s two guards: ``room_selectable_kinds`` filters
    it out at every read anyway, so the value can stay visible in the admin
    config view as what the operator wrote while granting nothing.

    A warning rather than nothing, because this list is a gate and a name that
    matches no kind is the "typo that did nothing" shape — it is offered to no
    user and refused by nothing, so without a line here the operator sees a
    feature that does not work and no reason why. ``resolve_brain_kind``'s own
    refusal cannot cover it: that fires when a room *pins* a kind, and a name
    the picker never offered is a name no room can pin.

    Once per load, like the unknown-``fallback`` warning beside it, and only
    where an entry is actually wrong.
    """
    from .brain import KNOWN_BRAIN_KINDS

    unknown = [
        name for name in (config.brain.room_selectable or [])
        if name not in KNOWN_BRAIN_KINDS
    ]
    if unknown:
        report_problem(
            "warning", ("brain", "room_selectable"),
            "[brain] room_selectable names %s, which %s not a known brain kind "
            "%s; no room will be offered %s",
            ", ".join(repr(name) for name in unknown),
            "are" if len(unknown) > 1 else "is",
            sorted(KNOWN_BRAIN_KINDS),
            "them" if len(unknown) > 1 else "it",
        )


def _validate_claude_code_brain(config: "Config") -> None:
    """Correct a ``[brain.claude_code]`` block that would misreport the plan.

    Three rules, each logging one WARNING and correcting in place. None of them
    can refuse to load, and none of them does any I/O — this runs inside every
    ``load_config``, and the subscription poll itself is deliberately reached
    only from a diagnostic path.

    1. Both percentages clamp to ``[0, 100]``. A threshold outside the range the
       endpoint reports is either unreachable or always tripped.
    2. ``warn > high`` (after clamping) is corrected to ``warn = high``. An
       inverted pair makes the amber band unreachable, which is more likely a
       typo than an intent.
    3. ``cache_ttl_seconds`` and ``timeout_seconds`` floor at 1. A zero TTL
       would fetch on every dashboard poll — the cache exists precisely so the
       whole deployment pays for one fetch per window.

    A non-finite value is substituted with the shipping default rather than
    clamped or floored, on both the percentage and the timeout paths. Clamping
    a NaN percentage would land it at 0.0, i.e. WARN at every utilization for
    ever, on a check whose whole point is that it does not cry wolf; and an
    ``inf`` timeout is both an unbounded socket read and a value the admin
    config pane cannot serialize. The loader's own parse already rejects these
    at the point they enter, so this is the guard for a ``Config`` assembled
    some other way.

    ``stale_after_seconds`` is deliberately not floored: zero there means "treat
    any stale reading as too old", which is a coherent thing to ask for.
    """
    cc = config.brain.claude_code
    base = ("brain", "claude_code")

    def _clamp_percent(name: str, raw: float, default: float) -> float:
        # A non-finite value is not "out of range", it is "not a number", and
        # clamping it would land it at 0.0 — which means WARN at every
        # utilization, forever, on a check whose whole point is that it is not
        # alarming. Substitute the shipping default instead. (NaN compares
        # False against everything, so min/max would silently keep the 0.0.)
        if not math.isfinite(raw):
            report_problem(
                "discarded", (*base, name),
                "[brain.claude_code] %s=%r is not a finite number; using %r",
                name, raw, default,
            )
            return default
        clamped = min(100.0, max(0.0, float(raw)))
        if clamped != raw:
            report_problem(
                "discarded", (*base, name),
                "[brain.claude_code] %s=%r is outside [0, 100]; using %r",
                name, raw, clamped,
            )
        return clamped

    _defaults = ClaudeCodeBrainConfig()
    cc.subscription_usage_warn_percent = _clamp_percent(
        "subscription_usage_warn_percent",
        cc.subscription_usage_warn_percent,
        _defaults.subscription_usage_warn_percent,
    )
    cc.subscription_usage_high_percent = _clamp_percent(
        "subscription_usage_high_percent",
        cc.subscription_usage_high_percent,
        _defaults.subscription_usage_high_percent,
    )

    if cc.subscription_usage_warn_percent > cc.subscription_usage_high_percent:
        report_problem(
            "discarded", (*base, "subscription_usage_warn_percent"),
            "[brain.claude_code] subscription_usage_warn_percent=%r is above "
            "subscription_usage_high_percent=%r, which leaves no amber band; "
            "lowering warn to %r",
            cc.subscription_usage_warn_percent,
            cc.subscription_usage_high_percent,
            cc.subscription_usage_high_percent,
        )
        cc.subscription_usage_warn_percent = cc.subscription_usage_high_percent

    # `not (x >= 1)` rather than `x < 1`, so a NaN that reached the dataclass
    # some way other than the loader's own parse is corrected instead of
    # sailing through — every comparison against NaN is False, which is exactly
    # how a floor written the obvious way lets one past.
    if not (cc.subscription_usage_cache_ttl_seconds >= 1):
        report_problem(
            "discarded", (*base, "subscription_usage_cache_ttl_seconds"),
            "[brain.claude_code] subscription_usage_cache_ttl_seconds=%r would "
            "fetch on every read; using 1",
            cc.subscription_usage_cache_ttl_seconds,
        )
        cc.subscription_usage_cache_ttl_seconds = 1

    if not (cc.subscription_usage_timeout_seconds >= 1):
        report_problem(
            "discarded", (*base, "subscription_usage_timeout_seconds"),
            "[brain.claude_code] subscription_usage_timeout_seconds=%r is below "
            "one second; using 1",
            cc.subscription_usage_timeout_seconds,
        )
        cc.subscription_usage_timeout_seconds = 1.0
    elif not math.isfinite(cc.subscription_usage_timeout_seconds):
        # An unbounded socket timeout on a diagnostic path, and a value the
        # admin config pane cannot serialize — starlette renders JSON with
        # allow_nan=False, so one `inf` here 500s GET /api/admin/config for the
        # whole instance.
        report_problem(
            "discarded", (*base, "subscription_usage_timeout_seconds"),
            "[brain.claude_code] subscription_usage_timeout_seconds=%r is not "
            "finite; using %r",
            cc.subscription_usage_timeout_seconds,
            _defaults.subscription_usage_timeout_seconds,
        )
        cc.subscription_usage_timeout_seconds = _defaults.subscription_usage_timeout_seconds


def _apply_default_log_file(config: "Config", data: dict) -> None:
    """The image's default app log, where the config names no `[logging] file`.

    A default rather than an override: the image sets `ISTOTA_DEFAULT_LOG_FILE`,
    and a config that writes `file` at all, `file = ""` included, keeps its own
    choice. `console` becomes `both` so `docker logs` still carries everything.
    """
    default = os.environ.get("ISTOTA_DEFAULT_LOG_FILE", "").strip()
    section = data.get("logging")
    if not default or (isinstance(section, dict) and "file" in section):
        return
    config.logging.file = default
    if config.logging.output == "console":
        config.logging.output = "both"


def _apply_user_profiles(config: "Config") -> None:
    """Merge ``user_profiles`` rows into ``config.users``.

    Best-effort: a missing/unreadable DB does not fail config loading
    (callers like ``istota init`` run before the DB exists). The DB wins for
    profile-shaped fields; TOML keeps resources and briefings.
    """
    config._user_registry_complete = False
    try:
        from . import user_profiles as _up  # avoid import cycles at module load
    except Exception:  # pragma: no cover - defensive
        return

    if config._configured_user_ids is None:
        config._configured_user_ids = set(config.users)
    db_path = config.db_path
    if db_path is None or not Path(db_path).exists():
        return

    try:
        rows = _up.list_profiles(Path(db_path))
    except Exception as e:  # pragma: no cover - defensive
        # WARNING, not DEBUG: the overlay now carries security-relevant fields.
        # A user who tightened `outbound_approval` past the operator floor loses
        # that tightening when this is skipped — it never falls *below* the
        # floor, so the operator's contract holds, but the user's own choice is
        # silently undone and at DEBUG nothing records it.
        logger.warning(
            "user_profiles overlay skipped (%s); per-user settings fall back to "
            "TOML values and operator defaults for this load", e,
        )
        return

    _merge_profile_rows(config, rows)
    config._user_registry_complete = True
    from .groups.system import refresh_all_users
    try:
        refresh_all_users(config)
    except Exception:
        logger.warning("All users reconciliation failed; keeping membership intervals")


def _merge_profile_rows(config: "Config", rows: dict) -> None:
    """Overlay ``user_profiles`` rows onto ``config.users``.

    Known users are updated in place, field by field. New users are built
    first and published by replacing the dict rather than inserting into it:
    this also runs on a live process (`refresh_user_profiles_if_changed`),
    and inserting a key while another thread iterates `config.users` raises
    `RuntimeError` in that thread.

    ``rows`` is the whole table, so a user this process took from a row that
    is now gone has been removed and leaves `config.users` the same way. A user
    named in config.toml stays: the row only overlaid them (#1016).
    """
    from . import user_profiles as _up  # avoid import cycles at module load

    if config._configured_user_ids is None:
        config._configured_user_ids = set(config.users)
    current = config.users
    from .lib.user_ids import user_id_index
    # Validate the whole snapshot before changing any existing profile.
    user_id_index([*current, *rows])
    removed = config._profile_user_ids - set(rows) - config._configured_user_ids
    config._profile_user_ids.difference_update(removed)
    config._profile_user_ids.update(rows)
    added: dict[str, UserConfig] = {}
    for user_id, profile in rows.items():
        existing = current.get(user_id)
        if existing is None:
            existing = UserConfig(display_name=profile.display_name or user_id)
            added[user_id] = existing
        _up.merge_into_user_config(profile, existing)
    if added or removed:
        config.users = {
            **{uid: uc for uid, uc in current.items() if uid not in removed},
            **added,
        }


_profile_refresh_lock = threading.Lock()


def refresh_user_profiles_if_changed(
    config: "Config", *, min_interval: float = 0.0,
    busy_timeout_ms: int | None = None,
) -> bool:
    """Re-apply the ``user_profiles`` and ``briefing_configs`` overlays when
    either table has changed.

    ``config.users`` is a snapshot taken at load, so a profile or briefing
    schedule written after that (the settings page, ``istota user ensure``,
    the briefings skill) reached no running process until it restarted.
    Triggers on both tables bump the single ``profile_generation`` row; this
    reads it and re-applies both overlays only when it moved (#1088). True
    when they were re-applied.

    ``min_interval`` (seconds, monotonic) skips the read when this config was
    checked more recently than that, for callers on a request path.
    ``busy_timeout_ms`` bounds the lock wait, for the scheduler's main loop.
    Never raises: a failure is logged (WARNING once, then DEBUG until a
    success) and keeps the previous snapshot, and the generation is not
    recorded, so the next call tries again. A user whose row was deleted leaves
    the snapshot (`_merge_profile_rows`).
    """
    now = time.monotonic()
    if min_interval > 0 and now - config._profile_checked_at < min_interval:
        return False
    config._profile_checked_at = now

    # Serialised: two web threads interleaving read-merge-record could apply
    # older rows after newer ones and then record the newer generation.
    with _profile_refresh_lock:
        try:
            db_path = config.db_path
            if db_path is None or not Path(db_path).exists():
                return False
            from . import user_profiles as _up  # avoid import cycles at module load

            # Generation before rows: a write landing between the two reads is
            # applied now and re-applied next call, never missed.
            generation = _up.read_profile_generation(
                Path(db_path), busy_timeout_ms=busy_timeout_ms,
            )
            if generation == config._profile_generation:
                return False
            rows = _up.list_profiles(Path(db_path), busy_timeout_ms=busy_timeout_ms)
            from . import user_briefings as _ub  # avoid import cycles at module load

            # Read before anything is applied, so a failed read changes nothing
            # and leaves the generation unrecorded for the next call.
            briefing_rows = _ub.list_briefings(
                Path(db_path), busy_timeout_ms=busy_timeout_ms,
            )
            _merge_profile_rows(config, rows)
            _apply_user_briefings(config, rows=briefing_rows, add_users=False)
            config._user_registry_complete = True
            from .groups.system import refresh_all_users
            refresh_all_users(config, busy_timeout_ms=busy_timeout_ms)
        except Exception as e:  # noqa: BLE001
            level = logging.DEBUG if config._profile_refresh_failing else logging.WARNING
            logger.log(
                level,
                "user_profiles refresh failed (%s); keeping the previous "
                "per-user settings", e,
            )
            config._profile_refresh_failing = True
            config._user_registry_complete = False
            return False
        config._profile_generation = generation
        config._profile_refresh_failing = False
        return True


def _apply_user_resources(config: "Config") -> None:
    """Merge ``user_resources`` rows into ``config.users[*].resources``.

    DB rows are appended as ``ResourceConfig`` entries so every existing call
    site that walks ``user_config.resources`` (executor merge,
    webhook_receiver, money/feeds loaders, secrets_store import) sees
    DB-managed resources transparently. Dedup key is ``(type, path)`` — DB
    wins, matching the user_profiles precedence rule.

    Best-effort: a missing DB does not fail config loading.
    """
    try:
        from . import db as _db
    except Exception:  # pragma: no cover - defensive
        return

    db_path = config.db_path
    if db_path is None or not Path(db_path).exists():
        return

    user_ids: set[str] = set(config.users.keys())
    try:
        with _db.get_db(db_path) as conn:
            rows = conn.execute(
                "SELECT DISTINCT user_id FROM user_resources"
            ).fetchall()
            user_ids.update(r["user_id"] for r in rows)

            for user_id in user_ids:
                db_resources = _db.get_user_resources(conn, user_id)
                if not db_resources:
                    continue
                user_config = config.users.get(user_id)
                if user_config is None:
                    user_config = UserConfig(display_name=user_id)
                    config.users[user_id] = user_config

                # Drop TOML rows that the DB also owns (same type+path).
                db_keys = {(r.resource_type, r.resource_path) for r in db_resources}
                user_config.resources = [
                    rc for rc in user_config.resources
                    if (rc.type, rc.path) not in db_keys
                ]

                # Append DB rows as ResourceConfig entries. Pull credentials
                # the loader normally splits out (base_url, api_key) into
                # the dataclass's flat fields so secrets_store._IMPORT_MAP
                # and Karakeep's loader keep working unchanged.
                # _allow_obsolete: a stale obsolete-type row may still exist
                # on first startup after the modules refactor; the next
                # _migrate_obsolete_resources pass absorbs and deletes it.
                for r in db_resources:
                    rc = ResourceConfig(
                        type=r.resource_type,
                        path=r.resource_path,
                        name=r.display_name or "",
                        permissions=r.permissions or "read",
                        extra=dict(r.extras or {}),
                        _allow_obsolete=True,
                    )
                    rc.from_db = True
                    user_config.resources.append(rc)
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("user_resources overlay skipped: %s", e)


def _migrate_obsolete_resources(config: "Config") -> None:
    """Absorb obsolete resource credentials into secrets, then drop the rows.

    Sequence:

    1. ``secrets_store.import_from_user_configs`` — copies credentials out of
       ``[[resources]]`` extras for the retired types (karakeep base_url,
       overland.ingest_token, monarch session_token, etc.) into the
       encrypted secrets table. Idempotent; rows already in the table are
       not overwritten.
    2. ``db.cleanup_obsolete_resources`` — deletes the matching rows from
       the ``user_resources`` DB table so they stop being merged into
       ``uc.resources`` on future loads.
    3. Filter ``uc.resources`` in memory so the rest of this load cycle
       sees the post-cleanup state (the executor merge, scheduler hooks,
       etc. all read this list).

    Best-effort: a missing/unreadable DB or unset ``ISTOTA_SECRET_KEY`` is
    not fatal — startup continues and the operator sees the warning.
    """
    try:
        from . import db as _db  # noqa: PLC0415
        from istota.credentials import store as _ss  # noqa: PLC0415
    except Exception:  # pragma: no cover - defensive
        return

    db_path = config.db_path
    if db_path is None or not Path(db_path).exists():
        return

    try:
        _ss.import_from_user_configs(db_path, config.users)
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("secrets import failed: %s", e)

    try:
        removed = _db.cleanup_obsolete_resources(db_path)
        if removed:
            logger.info(
                "dropped %d obsolete resource row(s) (types: %s)",
                removed, ", ".join(_db._OBSOLETE_RESOURCE_TYPES),
            )
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("obsolete resource cleanup failed: %s", e)

    # Filter uc.resources in memory so the rest of this load cycle sees the
    # post-cleanup state (the executor merge, scheduler hooks, etc. all read
    # this list).
    obsolete = set(_db._OBSOLETE_RESOURCE_TYPES)
    for uc in config.users.values():
        uc.resources = [rc for rc in uc.resources if rc.type not in obsolete]


def _apply_user_briefings(config: "Config", *, rows=None, add_users: bool = True) -> None:
    """Build ``config.users[*].briefings`` from ``briefing_configs`` rows.

    The table is the only source. Disabled rows are left out, so
    ``check_briefings`` never sees them. A row an administrator holds stays in:
    ``db.create_task`` refuses it, so a resume takes effect without a reload.
    Config-authored ``blocks`` from the
    retired ``[users.X.briefings]`` ride on the row of the same name: rows never
    carry blocks, and the module-DB seeder reads them from here once.

    Runs at load, at daemon boot, and from `refresh_user_profiles_if_changed`
    whenever a `briefing_configs` write moves `profile_generation` (#1088).
    That live call passes ``add_users=False``: a row whose owner is not in
    ``config.users`` does not make them a user, since the registry is the
    profile overlay's (#1016) and inserting into the dict races its readers.
    Best-effort: a missing DB does not fail config loading.
    """
    try:
        from . import user_briefings as _ub  # avoid import cycles at module load
    except Exception:  # pragma: no cover - defensive
        return

    db_path = config.db_path
    if db_path is None or not Path(db_path).exists():
        return

    try:
        if rows is None:
            rows = _ub.list_briefings(Path(db_path))
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("user_briefings overlay skipped: %s", e)
        return

    by_user: dict[str, list] = {}
    for row in rows:
        by_user.setdefault(row.user_id, []).append(row)

    for user_id in [*config.users, *(u for u in by_user if u not in config.users)]:
        user_config = config.users.get(user_id)
        if user_config is None:
            if not add_users:
                continue
            user_config = UserConfig(display_name=user_id)
            config.users[user_id] = user_config

        blocks_by_name = {
            b.name: b.blocks for b in user_config.legacy_briefing_seeds if b.blocks
        }
        briefings = []
        for r in by_user.get(user_id, []):
            if not r.enabled:
                continue
            bc = BriefingConfig(
                name=r.name,
                cron=r.cron,
                title=r.title,
                conversation_token=r.conversation_token,
                output=r.output,
                components=dict(r.components),
                blocks=blocks_by_name.get(r.name, []),
            )
            bc.from_db = True
            briefings.append(bc)
        user_config.briefings = briefings


def shared_block_from_row(r) -> BriefingSharedBlock:
    """A ``shared_block_configs`` row as the definition generation runs."""
    return BriefingSharedBlock(
        name=r.name,
        cron=r.cron,
        title=r.title or "",
        directive=r.directive if r.directive else None,
        render_mode=r.render_mode or "synthesis",
        enabled=bool(r.enabled),
        trusted=bool(r.trusted),
        sources=list(r.sources or []),
    )


def _apply_shared_blocks(config: "Config") -> None:
    """Overlay ``shared_block_configs`` rows onto ``config.briefings.shared_blocks``.

    DB wins by ``name`` (an admin's web edit survives operator re-runs); a DB row
    replaces a config/TOML block of the same name, and DB-only rows are appended.
    A disabled DB row still overlays (present-but-muted) — ``check_shared_blocks``
    already skips a block that isn't ``enabled``.

    Best-effort: a missing/unreadable DB leaves the config-only blocks in place,
    so the server still runs on TOML/DEFAULT definitions.
    """
    db_path = config.db_path
    if db_path is None or not Path(db_path).exists():
        return

    try:
        from . import db as _db
        with _db.get_db(Path(db_path)) as conn:
            rows = _db.list_shared_block_configs(conn)
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("shared_block_configs overlay skipped: %s", e)
        return

    if not rows:
        return

    db_by_name = {r.name: r for r in rows}
    merged: list[BriefingSharedBlock] = []
    seen: set[str] = set()
    for block in config.briefings.shared_blocks:
        if block.name in db_by_name:
            merged.append(shared_block_from_row(db_by_name[block.name]))
        else:
            merged.append(block)
        seen.add(block.name)
    for r in rows:
        if r.name not in seen:
            merged.append(shared_block_from_row(r))
    config.briefings.shared_blocks = merged
