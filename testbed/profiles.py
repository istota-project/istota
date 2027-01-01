"""What a scenario declares it needs, and what a stack is keyed by.

A **profile** is a named shape plus the set of services it runs plus any extra
config. Profiles rather than one stack with everything enabled: a stack with
every subsystem on would have the daemon polling mail, feeds and Talk during
every unrelated test, which makes the quiesce wait the dominant cost and couples
every test to every background loop. Profiles rather than today's per-test
stack, for the arithmetic — a per-test `up`/`down --volumes` is about twelve
seconds on the lean shape and minutes on the full one, and six subsystems on
that model produces a tier nobody runs.

There is no `backend` field. The storage mode follows the shape: every lean
profile boots local storage (`/data/workspace`), the shipped default, and the
full profile boots full Nextcloud integration against the fixture. So a lean
stack is also the booted witness for the Nextcloud-free install, and adding a
Nextcloud stub to the lean shape for an unrelated reason would delete that.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

#: The compose overlay that runs the mail container, on either shape.
#:
#: A literal path rather than an import from `services.mail`, which would make
#: this module import a service module and close a cycle: `services/__init__`
#: is what resolves a profile's service names.
MAIL_OVERLAY = Path(__file__).resolve().parent / "compose" / "mail" / "mail.yml"
MAIL_WEB_OVERLAY = MAIL_OVERLAY.with_name("web.yml")

#: What makes the daemon trust the certificate of the https forge.
FORGE_OVERLAY = Path(__file__).resolve().parent / "compose" / "forge.yml"
#: The Forgejo server itself. It needs the one above for the same certificate.
FORGEJO_OVERLAY = FORGE_OVERLAY.with_name("forgejo.yml")


@dataclass(frozen=True)
class Profile:
    """A stack shape plus the services pointed at it."""

    name: str
    """The pool key. Two profiles sharing a name would share a stack."""

    shape: Literal["lean", "full"] = "lean"
    """Whether the stack carries the Nextcloud fixture.

    Both are the shipped compose file plus `testbed/compose/testbed.yml`, booted
    through the shipped entrypoint from a `config.toml` the testbed writes.
    `lean` stops there: istota, web and nginx, local storage, seconds to
    healthy. `full` adds `testbed/compose/nextcloud.yml` (postgres, redis and a
    provisioned Nextcloud 30) and runs istota in full Nextcloud integration
    against it: a minute or so to healthy on a cold volume set.
    """

    services: tuple[str, ...] = ("model",)
    """Registry names, resolved through `services.REGISTRY`.

    Every profile carries `model`: a stack with no scripted endpoint has no
    deterministic task, and every scenario in the tier runs one.
    """

    config: dict = field(default_factory=dict)
    """A `config.toml` fragment, merged after every service's `config()`.

    For an axis that is a config value rather than a service — a poll interval
    shortened so a mail scenario does not wait a minute, say. It may override a
    service's key; two services may not set the same one.
    """

    image: str = ""
    """A prebuilt image tag; empty means build from the checkout.

    Non-empty selects the prebuilt compose overlay. The image is a compose-level
    property, so a scenario needing a *different* image is a different profile
    rather than a flag on an existing one.
    """

    compose_overlays: tuple[Path, ...] = ()
    """Extra `-f` files, merged over the shape's base in order."""

    compose_profiles: tuple[str, ...] = ()
    """Compose profiles to activate, as `--profile` arguments.

    Distinct from this class's own `name`, which is a *testbed* profile and
    keys the pool. A compose profile is the shipped file's mechanism for a
    service that is declared but not started by default — `browser`,
    `location`, and now `signaling` — and activating one is what makes the tier
    boot the file an operator boots rather than substituting a harness file for
    it. It rides in the argument list beside `--project-name`, so `ps`, `logs`
    and `down` see the same service set `up` did; a profile passed only to `up`
    leaves a running container that `down` does not know to remove.
    """

    browser_image: str = ""
    """A prebuilt browser image tag, for a profile that starts the `browser`
    compose profile. Filled in by the fixture that builds it (the Chrome image
    takes long enough that compose's own build would run past `up`'s timeout),
    the way `no-forge`'s image is."""

    plugins_dir: str = ""
    """A host `plugins/` directory laid out as `istota-stack` keeps it, with
    `installed/site` already built.

    Non-empty adds the shipped `docker-compose.plugins.yml` and sets
    `ISTOTA_PLUGINS_DIR` to this path, which is what `istota-stack`'s
    `compose()` does on a VM whose `plugins/installed` exists. Empty is every
    other stack: no overlay, no bind, no plugins. Filled in by the fixture that
    builds the tree before boot, the way `no-forge`'s image is."""

    web: bool = False
    """Whether a lean stack starts the shipped `web` and `nginx` services.

    Off by default: few need it (`browser` for its own row 17 and the health
    extraction hand-off, `claude-code` for the web process's model calls), and two more containers
    per session-scoped stack cost boot time and memory across nine stacks. The
    file booted is the shipped one either way; the full shape always starts
    both, since its scenarios sign in through them.
    """


#: Both mail profiles poll every five seconds rather than every sixty, which
#: would otherwise put a minute of dead wait into every mail scenario on a
#: session-scoped stack.
#:
#: And they give the stack's one user an address of their own. Without it
#: `config.users["testuser"]` has no address and neither the sender-match rung
#: nor the plus-address rung can resolve — `extract_user_from_recipient`
#: requires the tag to name a user that exists.
#:
#: `@ext.test` rather than `@bot.test`: the mail server collapses every
#: recipient at the bot's own domain into the bot mailbox, so a user address
#: inside it would make the bot the recipient of its own replies.
MAIL_CONFIG: dict = {
    "scheduler": {"email_poll_interval": 5},
    "users": {"testuser": {"email_addresses": ["testuser@ext.test"]}},
}

#: With the night's memory pass on, a user of one test takes turns of a later test's
#: script: it runs a minute after a boot past 02:00.
BASE = Profile("base", config={"sleep_cycle": {"enabled": False}})
GROUP_MEMORY = Profile("group-memory", web=True)
#: These two run with the network sandbox off, and only they do. That turns the
#: credential broker off too, which is the other way a token travels: the skill
#: proxy hands it to `gh`, `glab` and git's helper by name, and no other profile
#: drives the framework credential shim inside a real sandbox. With no broker
#: nothing writes the sandbox a trust bundle, so what `FORGE_OVERLAY` sets for
#: the daemon is passed on to the task (`/etc/ssl` is bound in both).
FORGE_CONFIG: dict = {"security": {
    "network": {"enabled": False},
    "passthrough_env_vars": [
        "LANG", "LC_ALL", "LC_CTYPE", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_SSL_CAINFO",
    ],
}}

FORGE = Profile(
    "forge", services=("model", "gitlab"), config=FORGE_CONFIG, compose_overlays=(FORGE_OVERLAY,),
)

#: The forge as `istota setup` leaves an install: the network sandbox on, so a
#: task holds a placeholder and the broker puts the user's own token in. Its
#: tasks are in rooms, since access is given to rooms, and the memory pass over a
#: new room would take turns of a later test's script.
FORGE_BROKER = Profile(
    "forge-broker", services=("model", "gitlab"), compose_overlays=(FORGE_OVERLAY,),
    config={"channel_sleep_cycle": {"enabled": False}},
)

#: A real Forgejo for `tea`, with the defaults and rooms as above. The daemon
#: starts with the server's address and nobody's account.
FORGEJO = Profile(
    "forgejo", services=("model", "forgejo"), compose_overlays=(FORGE_OVERLAY, FORGEJO_OVERLAY),
    config=FORGE_BROKER.config,
)

#: Parity rows 2 and 3: the TLS stub is the allowlisted host a tunnel can reach,
#: the plain HTTP forge stub the allowlisted host that speaks no TLS (the
#: developer skill allowlists a configured forge's URL), the scripted model
#: endpoint the host that is not allowlisted, and the network sandbox is on as
#: `istota setup` leaves it.
NETWORK = Profile("network", services=("model", "gitlab-http", "tls"))

# No config of its own: ntfy is a per-user connected service in the encrypted
# secrets store rather than a config block, so the scenario points the daemon at
# the stub with `istota secret ensure` inside the container, and the stub's own
# `config()` grants its host to ntfy in `[private_hosts]`.
NOTIFY = Profile("notify", services=("model", "ntfy"))

#: No config of its own: the feeds module is on by default (modules are
#: opt-out), the stub is pointed at by seeded DB rows, and the stub's own
#: `config()` lists its host in `[feeds] private_hosts`.
FEEDS = Profile("feeds", services=("model", "feeds"))

#: The signaling server, run for real, driven from the harness.
#:
#: The honest limit of this profile is that it cannot exercise istota's own
#: authentication at all: hello-v2 needs a Nextcloud to mint and sign a JWT and
#: to publish the public key the server verifies it against, and there is no
#: Nextcloud on the lean shape. `[talk.signaling] enabled` is therefore
#: *not* set here — the daemon's `require_hpb` refusal would stop the container
#: booting — so the daemon in this stack is a bystander and the scenario drives
#: istota's protocol module against the container itself.
#:
#: What that buys is everything the full tier is too slow and too coarse for:
#: the `welcome` feature negotiation against a real server, the `chat-relay`
#: gate and its refresh-only fallback, real relayed frames through
#: `parse_event`, a server restart mid-session, resume versus a fresh hello, and
#: an idle connection outliving the server's 60-second read deadline. Six to
#: nine seconds a boot against fifty to eighty-four.
SIGNALING = Profile(
    "signaling",
    services=("model", "signaling"),
    compose_profiles=("signaling",),
)

#: The shipped `browser` service on its own network (parity row 17), with the
#: signaling server up beside it so the witness has every neighbour the browser
#: must not reach. The signaling service supplies that container's secrets; the
#: daemon does not use either container here, and nothing in config turns
#: them on.
BROWSER = Profile(
    "browser",
    services=("model", "signaling"),
    compose_profiles=("browser", "signaling"),
    web=True,
)

#: A public job refuses to run with no browser configured, and what it holds is
#: the question here rather than what it browses, so no container is started.
PUBLIC_JOB = Profile("public-job", config={"browser": {"enabled": True}})

#: The `claude_code` brain on the daemon itself: the image's own `claude`, which
#: speaks to the scripted endpoint's Anthropic half in plain http
#: (`stack.lean_config` writes its address). The network sandbox is on, so the
#: CLI gets a network namespace. With `web`, whose container can make none and
#: asks the daemon for its model calls.
CLAUDE_CODE = Profile(
    "claude-code", web=True,
    config={
        "brain": {"kind": "claude_code", "claude_code": {"auth": "api_key"}},
        "providers": {"anthropic": {"api_key": "unused-by-the-scripted-endpoint"}},
    },
)

#: A skill plugin installed beside the image, as `istota-stack plugins sync`
#: leaves one. Its own profile because the bind is a compose-level property and
#: a plugin is in every task's skill index on the stack that has it. The tree is
#: built before boot and its path filled in by the fixture that builds it.
PLUGINS = Profile("plugins")

# The negative control: the same profile on an image with the forge binaries
# removed, reproducing ISSUE-263. The tag is empty here and filled in by the
# fixture that builds the control, because it is derived from whatever the
# session's real image turned out to be — there is no constant to write down.
NO_FORGE = Profile(
    "no-forge", services=("model", "gitlab"), config=FORGE_CONFIG, compose_overlays=(FORGE_OVERLAY,),
)

# There is no `cache` profile, and the reason it went is the reason it existed.
# It was `forge` plus `ISTOTA_SECURITY_SANDBOX_CACHE_DIR`, kept separate so the
# cache bind stayed out of every other forge scenario. The daemon now derives
# the cache from `developer.repos_dir` instead — `{repos_dir}/{user_id}/`
# `.package-caches`, per user, inside the subtree the sandbox binds — and does
# not read that key at all while `repos_dir` is set. So the profile's one
# variable was inert, and every forge stack carries the cache bind anyway, which
# leaves nothing for a second name to key on. `tests/smoke/`
# `test_sandbox_repos_isolation.py` runs on `forge`.

# Exactly one full profile, and the asymmetry with the lean shape above is
# deliberate. The argument for fine-grained profiles — that a stack with every
# subsystem enabled has the daemon polling mail, feeds and Talk during every
# unrelated test — is an argument about a thirty-second boot. It inverts at ten
# minutes: `StackPool` keys by profile name, so `full` and `full-mail` would be
# two cold boots of the same six containers to run four scenarios. One profile
# is where the tier spends its cold boot, and the extra poller is what the
# watermark discipline absorbs.
#
# And it carries mail, because a second full profile would be a second cold
# boot of the same six containers to run one attachment scenario.
#: And it runs the self-claim gate in `verify`, which the lean profile does not.
#:
#: `verify` is the mode worth exercising on the shape that has a real boot
#: behind it: it needs `authserv_id` set, refuses to start without it, and
#: decides between a message that runs and one that is held on the strength of
#: a header. And it is not the default, so an assertion that it reached the
#: daemon can fail.
#: And it reconciles rooms every 30 seconds rather than every 300.
#:
#: That interval is two things at once and the scenarios read it both ways. It
#: is the worst-case delay before a room created mid-session gets a watcher, so
#: 300 would mean five minutes of dead wait in any test that makes a room. And
#: it is the safety net — the reconciler compares each room's `lastMessage.id`
#: against the stored cursor and fetches the rooms that are behind — so it is
#: also the *slow* path a delivery assertion has to out-run to mean anything.
#: 30 keeps both usable: a watcher inside half a minute, and a delivery
#: assertion with a window well inside it that only the event stream can meet.
#:
#: Lower would be worse, not better. At 5 or 10 seconds the safety net would
#: deliver almost as fast as the stream and no latency assertion could tell the
#: two apart, which is the failure this tier has documented eight times.
FULL_CONFIG: dict = {
    **MAIL_CONFIG,
    "web": {"auth": ["nextcloud", "email"]},
    "email": {"confirm_sender_match": "verify"},
    "talk": {"signaling": {"room_sync_interval": 30}},
}

#: And it carries signaling, on the same arithmetic and for a reason of its own:
#: this is the *only* shape that can answer anything about hello-v2,
#: `participants/active` or Nextcloud's authorization, because all three need a
#: real Talk behind them. A second full profile would be a second cold boot of
#: the same six containers to run one chain.
#:
#: And ntfy, for `tests/full/test_email_rooms.py`: a push the product confines
#: to ntfy and email (`notifications.store.ROOM_FREE_SURFACES`) can only be told
#: apart from one on the whole alert route where that route also names a Talk
#: room, which is the one thing the lean `email` profile has no way to offer.
#: The stub runs in the pytest process and the daemon reaches it only through
#: the per-user secret the email seeding writes. Until a test seeds it, nothing
#: pushes there; after, testuser's alerts reach it for the rest of the session.
FULL = Profile(
    "full",
    shape="full",
    services=("model", "nextcloud", "mail", "signaling", "ntfy"),
    config=FULL_CONFIG,
    compose_overlays=(MAIL_OVERLAY, MAIL_WEB_OVERLAY),
    compose_profiles=("signaling",),
)

# The lean deployed mail path: a real mail server, a real daemon polling it, and
# no Nextcloud. `poll_emails` needs none for attachment-free mail, so everything
# except the attachment upload is reachable thirty seconds after `up` rather
# than a minute.
#
# It also lets a user connect the mail server as an account of their own
# (`tests/smoke/test_multi_account_email.py`). `mail` resolves to a
# compose-network address, which `mail.connect` refuses for a user account
# unless the operator lists the host; the CA is already trusted, since the
# overlay's `SSL_CERT_FILE` reaches every verified context the daemon builds.
MAIL = Profile(
    "mail",
    services=("model", "mail"),
    config={**MAIL_CONFIG, "mail_accounts": {"private_hosts": ["mail"]}},
    compose_overlays=(MAIL_OVERLAY,),
)

#: The email suite's lean profiles: mail, the model and an ntfy stub, with the
#: self-claim gate in `verify`.
#:
#: `verify` rather than `off`, because it is the mode in which a header decides
#: between running and holding, and `off` is already `mail`'s. So mail the
#: stack's own user sends from their own address must carry a passing
#: `Authentication-Results` stamp (`tests/support/email_flow.py`), or it is
#: held. ntfy because the suite asserts what every push carries, and a profile
#: without the stub could only count them.
EMAIL_CONFIG: dict = {
    **MAIL_CONFIG,
    "email": {"confirm_sender_match": "verify"},
}
EMAIL = Profile(
    "email",
    services=("model", "mail", "ntfy"),
    config=EMAIL_CONFIG,
    compose_overlays=(MAIL_OVERLAY,),
)
#: The same, with every outbound mail held for approval. A profile rather than
#: a runtime flip, because a lean boot is seconds and a config change reaching
#: a running daemon is not something a test can observe.
EMAIL_HOLD_ALL = Profile(
    "email-hold-all",
    services=("model", "mail", "ntfy"),
    config={
        **EMAIL_CONFIG,
        "email": {**EMAIL_CONFIG["email"], "outbound_approval_floor": "all"},
    },
    compose_overlays=(MAIL_OVERLAY,),
)

#: Every profile this package defines, for the guard that checks each one names
#: services that exist. A profile absent from here is invisible to that check,
#: so add to it when adding a profile.
ALL: tuple[Profile, ...] = (
    BASE,
    GROUP_MEMORY,
    FORGE,
    FORGE_BROKER,
    FORGEJO,
    NO_FORGE,
    NETWORK,
    NOTIFY,
    FEEDS,
    MAIL,
    EMAIL,
    EMAIL_HOLD_ALL,
    SIGNALING,
    BROWSER,
    PUBLIC_JOB,
    CLAUDE_CODE,
    PLUGINS,
    FULL,
)


def by_name(name: str) -> Profile:
    """The profile a test declared, or a message naming the ones that exist.

    A test declares its profile as a *string* (`@pytest.mark.profile("forge")`)
    so a scenario file needs no import from this package. The cost is that a
    typo is only caught here, so it is caught loudly: the alternative is a
    `KeyError` raised inside a session-scoped fixture, which pytest reports as
    an error on every test in the profile.
    """
    for profile in ALL:
        if profile.name == name:
            return profile
    raise KeyError(
        f"no profile named {name!r}; testbed.profiles defines "
        f"{[profile.name for profile in ALL]}"
    )
