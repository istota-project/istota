"""First-run setup (``istota setup``) for the one deployment shape.

It runs inside the istota image, as the daemon's uid, and writes
``/data/config/config.toml``, ``/data/config/admins`` and
``/data/.secret_key``; with ``--vm-dir`` it also writes the stack's ``.env``,
``host.env`` and one file per credential under ``secrets/``, which compose mounts
at ``/run/secrets`` and the entrypoint reads into the daemon's environment.
Nothing renders ``config.toml`` after this: the operator owns it. The terminal
wizard here and the web setup (``webui/setup_app.py``) share one answers object,
one validator and one writer.

The wizard logic is kept apart from I/O: prompts go through an injectable
``input_fn``, secrets through ``getpass_fn``, and the renderers are pure
functions of the answers.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import errno
import getpass
import itertools
import json
import logging
import os
import secrets
import shutil
import stat
import sys
import tempfile
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from istota.lib import local_models, toml_write
from istota.lib.rclone_conf import webdav_remote_for
from istota.lib.timezones import is_valid_timezone
from istota.sandbox.forge_cli import FORGES

if TYPE_CHECKING:
    from istota.config import EmailConfig
    from istota.mail.providers import MailProvider

logger = logging.getLogger("istota.setup")


DEFAULT_SPEECH_MODEL = next(iter(local_models.SPEECH_MODELS))

DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

#: How long the terminal waits for a provider's price list.
MODEL_LIST_SECONDS = 5.0


def default_anthropic_model() -> str:
    """The native brain's suggested model on Anthropic: the newest current
    Sonnet in the shipped catalogue, so a catalogue refresh moves it."""
    from istota.llm.catalog import latest_shipped_id  # noqa: PLC0415

    return latest_shipped_id("sonnet")


def default_openrouter_model() -> str:
    """The native brain's suggested model on OpenRouter, from the one place it
    is named, `llm/data/setup_defaults.json`. Not the Anthropic default by
    another name: most people come to OpenRouter for a cheaper model."""
    from importlib.resources import files  # noqa: PLC0415

    text = files("istota.llm").joinpath("data/setup_defaults.json").read_text(encoding="utf-8")
    return json.loads(text)["openrouter"]


def suggested_native_model(provider_id: str) -> str:
    """The main model setup suggests for a provider, "" for an own server,
    whose models only its operator knows."""
    if provider_id == "anthropic":
        return default_anthropic_model()
    if provider_id == "openrouter":
        return default_openrouter_model()
    return ""


#: The tiers setup can give a model of their own, with what each is used for.
#: `classifier` follows `fast`. The web page words the same three itself.
MODEL_TIERS: tuple[tuple[str, str], ...] = (
    ("fast", "small decisions, such as whether a group message is for Istota"),
    ("general", "background work: nightly memory, shared briefings, reading documents"),
    ("smart", "only where a room or a scheduled job asks for it"),
)


def tier_field(tier: str) -> str:
    """The answers field, web draft key and flag name of a tier's model."""
    return f"native_model_{tier}"


async def listed_models(provider_id: str, *, timeout: float) -> list[dict]:
    """The models a provider lists that can use tools, by id, with their price
    in dollars per million tokens (None where none is stated).

    For suggestions and prices only, so a failed or slow fetch is an empty
    list. Anthropic's come from the list istota ships.
    """
    from istota.llm import discovery  # noqa: PLC0415
    from istota.llm.catalog import shipped_anthropic_models  # noqa: PLC0415

    if provider_id == "anthropic":
        infos = [info for info in shipped_anthropic_models() if not info.deprecated]
    elif provider_id == "openrouter":
        try:
            fetched = await asyncio.wait_for(
                discovery.fetch_openrouter_catalog(DEFAULT_OPENROUTER_BASE_URL, timeout=timeout),
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001 - any failure is no list
            logger.info("setup: no OpenRouter model list (%s)", type(exc).__name__)
            return []
        infos = list(fetched.values())
    else:
        return []
    models = []
    for info in sorted(infos, key=lambda info: info.id):
        if not info.supports_tools:
            continue
        # The parser reads a missing price as zero, so a pair of zeros is not
        # shown as free.
        priced = bool(info.input_price_per_mtok or info.output_price_per_mtok)
        models.append({
            "id": info.id,
            "input_price": round(info.input_price_per_mtok, 6) if priced else None,
            "output_price": round(info.output_price_per_mtok, 6) if priced else None,
        })
    return models


# Reduced from web/static/octopus-sigil.webp; no image assets needed at runtime.
_SETUP_OCTOPUS = """\
      ▄▄████▄▄
    ▄██████▓▓▓▓▄
   ███████▓▓▓▓▓▓▄
   ███  ██▓▓  ▓▓▓
   ▀██▄▄██▓▓▄▄▓▓▀
    ▀███▓▓▓▓▓▒▒▀
▄▄  ▄██▓▓▓▓▒▒▒▄▄  ▄
▀▀▀▀▀▓▓▓▓▓▒▒▒▒▒▀▀▀▀▀
   ▄▓▓ ▓▓  ▒▄▀▒▒▄
   ▀   ▓▀  ▀▒   ▀"""

_SETUP_OCTOPUS_ASCII = r'''
      .-""""-.
     /      .:\
    |  o  o .::|
     \    .:::/
  _   '......'   _
 ( '-._      _.-' )
  '._  ''--''  _.'
    / /| || |\ \
   (_/ (_)(_) \_)
'''.strip("\n")

_SETUP_WORDMARK = r'''
 _     _       _
(_)___| |_ ___| |_ __ _
| (_-<|  _/ _ \  _/ _` |
|_/__/ \__\___/\__\__,_|
'''.strip("\n")


def setup_banner(encoding: str = "utf-8") -> str:
    logo = _SETUP_OCTOPUS
    try:
        logo.encode(encoding)
    except UnicodeEncodeError:
        logo = _SETUP_OCTOPUS_ASCII
    labels = dict(enumerate(_SETUP_WORDMARK.splitlines(), start=1))
    labels.update({6: "Your personal AI operating system.", 8: "Setup"})
    lines = []
    for index, line in enumerate(logo.splitlines()):
        lines.append(f"  {line:<20}  {labels.get(index, '')}".rstrip())
    return "\n" + "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Interactive prompts
# ---------------------------------------------------------------------------


def _ask(input_fn, prompt: str, default: str) -> str:
    suffix = f" [{default}]" if default else ""
    raw = input_fn(f"{prompt}{suffix}: ").strip()
    return raw or default


def _ask_yes_no(input_fn, prompt: str, default: bool, *, out=None, attempts: int = 3) -> bool:
    """A yes/no prompt. Empty takes the default; an unrecognised answer re-asks.

    Re-asking rather than reading anything unrecognised as "no", which is what
    this did. On a default-*No* prompt that reads as the default and so is
    invisible; on a default-*Yes* one it flips **away** from the answer the
    ``[Y/n]`` it just printed promised, so ``1``, ``true`` or ``yeah``
    silently disabled a module and wrote it into both the TOML and the profile
    row. The opt-out module prompts made that four questions rather than one.

    Bounded, and the last attempt takes the default rather than looping: a
    non-interactive ``input_fn`` that keeps returning the same value would
    otherwise spin forever, and a wizard that cannot be exited is worse than
    one that falls back to the answer it already printed.
    """
    d = "Y/n" if default else "y/N"
    for attempt in range(attempts):
        raw = input_fn(f"{prompt} [{d}]: ").strip().lower()
        if not raw:
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False
        if out is not None and attempt < attempts - 1:
            out(f"  Please answer y or n (Enter takes {'yes' if default else 'no'}).")
    return default


def _ask_port(input_fn, prompt: str, default: int, *, out=None, attempts: int = 3) -> int:
    """A port prompt. Empty takes the default; anything unusable re-asks.

    ``int(_ask(...))`` was the whole of this, so a typo, a pasted URL or an
    answer given one prompt out of step raised ``ValueError`` out of the
    wizard. Nothing is half-written when that happens — it is
    ahead of every write — but a first-run installer ending in a stack trace
    is a poor advertisement for the thing being installed, and this is the
    only other prompt that parses its answer. ``_ask_yes_no`` took the same
    treatment for the same class of input.

    The range is checked as well as the syntax, because the value reaches a
    bind: ``0`` and ``70000`` both parse and both fail later, when the stack
    starts, a long way from the question that produced them.

    Bounded rather than looping, exactly as ``_ask_yes_no`` is: a
    non-interactive ``input_fn`` that keeps returning the same value would
    otherwise spin forever, and the default is a working answer.
    """
    for attempt in range(attempts):
        raw = _ask(input_fn, prompt, str(default))
        try:
            port = int(raw)
        except (TypeError, ValueError):
            reason = f"'{raw}' is not a whole number"
        else:
            if 1 <= port <= 65535:
                return port
            reason = f"{port} is not a usable port"
        if out is not None and attempt < attempts - 1:
            out(f"  {reason}; enter a number between 1 and 65535 (Enter takes {default}).")
    if out is not None:
        out(f"  Falling back to {default}.")
    return default


def _flush_terminal_input() -> None:
    """Discard any pending terminal input before a secret prompt.

    A pasted value (e.g. the model id) can leave stray newlines queued in the
    terminal's input buffer; without this they auto-answer the next prompt with
    an empty line. Best-effort — a no-op on a non-tty / non-POSIX stdin.
    """
    try:
        import sys
        import termios

        termios.tcflush(sys.stdin, termios.TCIFLUSH)
    except Exception:  # pragma: no cover - platform / non-tty dependent
        pass


#: The opt-out modules, in the order they are asked about and rendered:
#: ``(ContainerAnswers field, module name, question)``. ``location`` is absent —
#: see ``ContainerAnswers.disabled_modules``.
_OPT_OUT_MODULES: tuple[tuple[str, str, str], ...] = (
    ("money_enabled", "money", "Enable the money module (double-entry accounting)?"),
    ("health_enabled", "health", "Enable the health module (body stats, lab results, documents)?"),
    ("feeds_enabled", "feeds", "Enable the feeds module (RSS/Atom/Tumblr reader)?"),
    ("briefings_enabled", "briefings", "Enable the briefings module (scheduled digests)?"),
)


def _collect_modules(a: ContainerAnswers, args, *, interactive, input_fn, out) -> None:
    """Ask about each opt-out module, honouring its ``--no-<name>`` flag.

    **A module whose install extra is missing is neither asked about nor
    recorded**, and the second half is the one that matters. ``money`` is the
    only entry in ``modules.MODULE_DEPENDENCIES`` today; without ``beancount``
    ``module_available()`` already hides it everywhere, so the prompt would be
    a question with no good answer — and writing ``money`` into
    ``disabled_modules`` because of it would turn a transient install state
    into a stored decision that survives a later install of the extra, with
    nothing on the machine saying why the module is
    still dark. The explicit flag still wins, because that is a decision the
    operator made rather than one derived from the environment.
    """
    from .modules import module_available  # noqa: PLC0415 - keep the import graph lean

    for field_name, module, question in _OPT_OUT_MODULES:
        if getattr(args, f"no_{module}", False):
            setattr(a, field_name, False)
            continue
        if not module_available(module):
            out(
                f"  The {module} module's optional dependencies are not "
                f"installed; leaving it out of setup (it stays hidden until "
                f"they are)."
            )
            continue
        if interactive:
            setattr(a, field_name, _ask_yes_no(input_fn, question, getattr(a, field_name), out=out))


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


class SetupError(RuntimeError):
    """A setup-blocking condition, reported to the user."""

    exit_code = 1


class SetupRefusal(SetupError):
    """A change turned down with nothing written, which `istota-stack` tells
    from a run that failed by its exit code (EX_CONFIG)."""

    exit_code = 78


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path``, never visible at a wider mode than 0600.

    ``write_text`` then ``chmod`` leaves the file world-readable with secrets
    in it for the interval between, which is a window on a multi-user host.

    Two narrowing steps, because ``O_CREAT``'s mode applies **only** to a file
    this call creates. On the ``--force`` re-run, where the file pre-exists, the
    mode argument is ignored entirely, so a ``config.toml`` sitting at 0644
    would be truncated and refilled with credentials at its original mode and
    only narrowed afterwards. ``fchmod`` on the open descriptor closes it before
    any byte is written. The ``path.chmod`` after is the fallback for a
    platform without ``fchmod``.

    UTF-8 explicitly: the rendered text carries an em dash, and ``os.fdopen``
    would otherwise encode with the locale's codec and raise under ``LC_ALL=C``
    *after* ``O_TRUNC`` had already emptied the file.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except (AttributeError, OSError):  # pragma: no cover - platform dependent
        pass
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    try:
        path.chmod(0o600)
    except OSError:  # pragma: no cover - platform dependent
        pass


def _ensure_admins_file(path: Path, user_id: str, out=print) -> None:
    """Create ``path`` naming ``user_id``, and never modify one that exists.

    An empty allowlist is read as "everyone is admin" by ``Config.is_admin``
    on a single-user config and as "nobody" by ``is_shared_kv_writer`` and
    the web admin gate, so an install with no file at all could not write a
    shared briefing block. This gives it a real, editable authorization
    artifact.

    **It only ever creates.** An existing file is left byte for byte alone,
    even when it does not name the user: appending would be a silent
    authorization widening, and on a re-run it would add whoever answered the
    wizard this time to an allowlist the operator manages. Refusing costs
    nothing that one edit cannot fix, and the line printed here says what to
    add.

    Membership is asked of ``load_admin_users`` rather than re-parsed, so the
    writer and the reader of this file cannot drift on what a line means.
    """
    if path.exists():
        from .config import load_admin_users  # noqa: PLC0415

        if user_id not in load_admin_users(str(path)):
            out(
                f"  {path} exists and does not name '{user_id}'; leaving it "
                f"untouched. Add that line yourself to allow shared-content "
                f"writes and the admin dashboard."
            )
        return
    path.write_text(
        "# Istota admin user ids - one per line, # comments.\n"
        "# Written by `istota setup`; edit freely.\n"
        f"{user_id}\n",
        encoding="utf-8",
    )


#: What a run outside the image is told. The standalone install it used to
#: set up was removed; the local VM replaced it.
NOT_IN_THE_IMAGE = (
    "istota setup configures the stack and runs inside the istota image "
    "(`istota-stack setup`). The standalone install was removed: on an Apple "
    "silicon Mac, install the local VM with `install.sh --local`, and move an "
    "existing standalone install into it with `istota-stack import-standalone`."
)


def setup_shape(args) -> str:
    """``container``: the flag, ``ISTOTA_SETUP_SHAPE`` (the image sets it) or
    ``--vm-dir``. Anything else is a run outside the image, refused before
    anything is written, since the half that ran there is gone."""
    shape = getattr(args, "shape", None) or os.environ.get("ISTOTA_SETUP_SHAPE", "")
    if not shape and getattr(args, "vm_dir", None):
        shape = "container"
    if shape != "container":
        raise SetupError(NOT_IN_THE_IMAGE)
    return shape


def run_setup(args, *, input_fn=input, out=print, getpass_fn=None) -> int:
    """Run the setup wizard. Returns a process exit code (0 = success)."""
    if getattr(args, "snapshot", None) or getattr(args, "restore", None):
        return run_rerun_snapshot(args, out=out)
    if getattr(args, "desktop_app", False):
        return run_desktop_app(args, out=out)
    if getattr(args, "forwarded_port", None) is not None:
        return run_forwarded_port(args, out=out)
    if any(getattr(args, name, None) not in (None, False)
           for name in ("public_address", "public_front", "no_public_address")):
        return run_public_address(args, out=out)
    if getattr(args, "web", False) or getattr(args, "local", False):
        from .webui import setup_app  # noqa: PLC0415 - FastAPI only for the web setup

        return setup_app.serve(args, out=out)

    setup_shape(args)
    if not getattr(args, "yes", False):
        out(setup_banner(getattr(sys.stdout, "encoding", None) or "ascii"))
    return run_container_setup(
        args, input_fn=input_fn, out=out,
        getpass_fn=getpass_fn or getpass.getpass,
    )


# ===========================================================================
# The container half: the one deployment shape
# ===========================================================================

#: The image's state volume, and the layout every container config names.
CONTAINER_DATA_DIR = Path("/data")
CONTAINER_DB_PATH = "/data/db/istota.db"
CONTAINER_TEMP_DIR = "/data/tmp"


def container_db_path(data_dir: Path, configured: str = CONTAINER_DB_PATH) -> Path:
    """A database path the config names under ``/data``, found under ``data_dir``."""
    path = Path(configured)
    if not path.is_relative_to(CONTAINER_DATA_DIR):
        return path
    return Path(data_dir) / path.relative_to(CONTAINER_DATA_DIR)

CONTAINER_REPOS_DIR = "/data/repos"
#: The devbox socket directories, one per-user volume mounted under each. Under
#: /data because the root phase hands writable mounts there to uid 10001, and a
#: fresh volume is root-owned (`devbox/compose_file.py` refuses anywhere else).
CONTAINER_DEVBOX_EXEC_DIR = "/data/devbox/exec"
CONTAINER_DEVBOX_CRED_DIR = "/data/devbox/cred"
#: The workspace in local storage mode: a directory on the state volume.
CONTAINER_LOCAL_WORKSPACE = "/data/workspace"
#: The workspace when the VM provides it as a mount, bound here: the rclone
#: mount of the bot's files in full Nextcloud integration, or the local VM's
#: host folder. The entrypoint refuses to start unless it is the mount expected.
CONTAINER_NEXTCLOUD_WORKSPACE = "/mnt/shared"
#: Where the workspace lives when Nextcloud is configured: the rclone mount of
#: the bot's files, or a directory on the state volume. Talk and the nextcloud
#: skill work in both.
WORKSPACE_CHOICES = ("mount", "local")
#: Where the image installs the real forge binaries, off PATH.
CONTAINER_FORGE_DIR = "/usr/local/lib/istota_forge"
#: The `browser` service's container name and API port.
CONTAINER_BROWSER_API_URL = "http://istota-browser:9223"
#: The `signaling` service as the daemon reaches it on the stack network.
CONTAINER_SIGNALING_URL = "http://signaling:8080"
CONTAINER_WEB_PORT = 8766
#: How many ``config.toml.bak.<stamp>`` copies a re-run keeps: istota-stack's
#: ``CONFIG_APPLY_BACKUPS``, the same number ``istota apply`` keeps.
RERUN_CONFIG_BACKUPS = 10

#: Every credential the container half can write, by the name of the file it
#: becomes under ``secrets/`` (compose mounts it at ``/run/secrets/<name>``).
#: The name is the environment variable the daemon reads it from, lowercased,
#: and ``istota-secrets`` in the image exports it under the uppercase name. All
#: but the two Claude Code ones are ``load_config``'s existing
#: ``ISTOTA_<SECTION>_<FIELD>`` overrides. ``docker-compose.yml`` declares
#: exactly this set (``tests/test_setup_container.py`` holds the two equal),
#: and compose refuses to start a service whose secret file is missing, so the
#: wizard writes every one of them, empty when unused.
SECRET_NAMES: tuple[str, ...] = (
    "anthropic_api_key",
    "claude_code_oauth_token",
    "istota_brain_native_api_key",
    "istota_nextcloud_app_password",
    "istota_web_oauth2_client_secret",
    "istota_web_session_secret_key",
    "istota_email_imap_password",
    "istota_caldav_password",
    "istota_developer_gitlab_token",
    "istota_developer_github_token",
    "istota_email_smtp_password",
    "istota_sms_telnyx_api_key",
    "istota_sms_telnyx_public_key",
    "istota_sms_telnyx_messaging_profile_id",
    "istota_google_workspace_client_secret",
    "istota_servarr_sonarr_api_key",
    "istota_servarr_radarr_api_key",
    "istota_servarr_lidarr_api_key",
    "istota_servarr_prowlarr_api_key",
    "istota_sms_twilio_auth_token",
    "istota_sms_twilio_api_key_sid",
    "istota_sms_twilio_api_key_secret",
    "istota_whatsapp_access_token",
    "istota_whatsapp_app_secret",
    "istota_whatsapp_verify_token",
    # Read only through `config.LEGACY_PROVIDER_SOURCES` for one release; setup
    # writes the provider files below instead and leaves these as they are.
    "istota_brain_native_extra_headers",
    "istota_provider_anthropic_api_key",
    "istota_provider_anthropic_extra_headers",
    "istota_provider_openrouter_api_key",
    "istota_provider_openrouter_extra_headers",
    # The key used only to list Anthropic's models. Read as a file by the
    # discovery fetch and never as a variable: `istota-secrets` skips it, and
    # compose mounts it on the daemon alone (DAEMON_ONLY_SECRETS).
    "istota_anthropic_listing_key",
    # What a caller of the browser API must hold. Compose mounts it on the
    # daemon and the browser, so not on web either.
    "istota_browser_api_token",
    # The browser consoles' VNC password. Compose mounts it on the browser
    # and web, never the daemon (CONSOLE_SECRETS).
    "istota_browser_vnc_password",
    # The VPN's WireGuard keys. Compose mounts them on the `vpn` service alone
    # (VPN_SECRETS).
    "istota_vpn_wireguard_private_key",
    "istota_vpn_wireguard_preshared_key",
    # What `[site] tunnel` connects with. Compose mounts it on the `cloudflared`
    # service alone (TUNNEL_SECRETS).
    "istota_cloudflare_tunnel_token",
)

#: Secret files that compose mounts on the `daemon` service and not on `web`.
DAEMON_ONLY_SECRETS: frozenset[str] = frozenset({
    "istota_anthropic_listing_key", "istota_browser_api_token",
})

#: Secret files that compose mounts on `browser` and `web` and never on
#: `daemon`: the VNC password x11vnc asks for, which the admin console's relay
#: in `web` answers (#1268). `istota-secrets` exports none of them.
CONSOLE_SECRETS: frozenset[str] = frozenset({"istota_browser_vnc_password"})

#: Secret files that neither `daemon` nor `web` mounts, with the variable that
#: tells both whether the file holds a key: "1" or "0" from `istota-stack`,
#: empty on a stack it did not start.
VPN_SECRETS: dict[str, str] = {
    "istota_vpn_wireguard_private_key": "ISTOTA_VPN_KEY_SET",
    "istota_vpn_wireguard_preshared_key": "ISTOTA_VPN_PRESHARED_KEY_SET",
}

#: Secret files that only the tunnel's container mounts. A person supplies the
#: token on the host, with the route it belongs to, so the admin page, the config
#: editor and its backups leave it alone.
TUNNEL_SECRETS: frozenset[str] = frozenset({"istota_cloudflare_tunnel_token"})

#: Secret files no person supplies: `istota-stack` and setup generate them, and
#: the admin page neither shows them nor takes a new value.
GENERATED_SECRETS: frozenset[str] = frozenset({
    "istota_browser_api_token", "istota_browser_vnc_password",
})

#: Ingress modes, as `host.env`'s INGRESS names them, mapped to the hop count the
#: web app subtracts from X-Forwarded-For: one for the compose nginx, plus one
#: for an upstream proxy in `proxied`.
INGRESS_HOPS = {"direct": 1, "proxied": 2, "local": 1}

#: `[scheduler] cron_max_staleness_minutes` under local ingress, which is the
#: local VM: it pauses while the Mac sleeps, and a job or briefing missed by
#: up to twelve hours then runs once on wake, an older one is skipped. A server
#: keeps the dataclass default.
LOCAL_CRON_MAX_STALENESS_MINUTES = 720

#: Compose profiles the wizard can turn on; each starts the service of the same
#: name. `location` starts nothing now that the web process serves the webhook
#: routes, and stays accepted so an existing `.env` naming it still validates.
CONTAINER_PROFILES = ("browser", "signaling", "location", "whatsapp-baileys")


@dataclass
class ContainerAnswers:
    """Everything the container half asks, and what it generates."""

    bot_name: str = "Istota"
    user_id: str = ""
    display_name: str = ""
    timezone: str = ""
    user_email: str = ""
    #: The public name the stack is reached by: nginx's server_name, the
    #: OAuth redirect, `[site] hostname`.
    hostname: str = "localhost"
    #: `[site] public_hostname` and `[site] tunnel`. Read, never asked, since
    #: `istota-stack public-address` sets them; written back where they work
    #: (`serves_public_address`).
    public_hostname: str = ""
    tunnel: str = ""
    ingress: str = "local"
    upstream_proxy: str = ""
    listen_addr: str = ""
    listen_port: int = 0
    tls_cert_source: str = "acme"
    #: The workspace is a folder the host shares in (the local VM's ~/Istota),
    #: rather than the state volume. Never with a Nextcloud.
    host_folder: bool = False
    # Nextcloud, full integration only. Empty url = local storage.
    nextcloud_url: str = ""
    nextcloud_public_url: str = ""
    nextcloud_username: str = "istota"
    nextcloud_app_password: str = ""
    nextcloud_dav_prefix: str = ""
    nextcloud_auto_share_bot_dir: bool = True
    #: "mount" or "local"; read only when a Nextcloud URL is given.
    workspace: str = "mount"
    talk_enabled: bool = True
    oauth_client_id: str = ""
    oauth_client_secret: str = ""
    email_login: bool = True
    # Brain.
    brain_kind: str = "claude_code"
    claude_code_oauth_token: str = ""
    #: The `claude` CLI's API key: the `anthropic` provider's key, written to
    #: `istota_provider_anthropic_api_key` (`[brain.claude_code] auth = "api_key"`).
    anthropic_api_key: str = ""
    #: The key used only to list Anthropic's models, on either auth path. A
    #: file only (`istota_anthropic_listing_key`), never a variable.
    anthropic_listing_key: str = ""
    #: The provider native uses: "anthropic", "openrouter" or an operator's own
    #: id. No default (D18). Empty with a `native_base_url` reads that URL the
    #: way `config.LEGACY_PROVIDER_SOURCES` does, which is what the web setup's
    #: presets and a pre-provider config give.
    native_provider: str = ""
    #: An operator's own provider only: its kind and base URL.
    native_provider_kind: str = ""
    native_base_url: str = ""
    native_model: str = ""
    #: A tier's own model on the same provider; empty is the main model.
    native_model_fast: str = ""
    native_model_general: str = ""
    native_model_smart: str = ""
    native_api_key: str = ""
    # Email.
    email_enabled: bool = False
    #: An id from `mail.providers`, "" for any other. Only shown.
    email_provider: str = ""
    imap_host: str = ""
    imap_port: int = 993
    imap_user: str = ""
    imap_password: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    bot_email: str = ""
    #: The receiving mail server's authserv-id. Set, the sender check reads
    #: that server's DMARC verdict (ISSUE-746).
    authserv_id: str = ""
    #: A re-run's `[email] confirm_sender_match` and authserv-id as the config
    #: has them: "" for a config without the key, None where email was not on.
    #: Read, never asked; `sender_match_answer` decides what is written.
    prior_sender_match: str | None = None
    prior_authserv_id: str = ""
    #: A re-run's `EMAIL_KEPT` settings, the mail domain they were written for,
    #: and the users the install had. Read, never asked.
    email_kept: dict = field(default_factory=dict)
    prior_mail_domain: str = ""
    prior_users: frozenset[str] = frozenset()
    # Calendar without Nextcloud.
    caldav_url: str = ""
    caldav_username: str = ""
    caldav_password: str = ""
    # Modules and profiles.
    location_enabled: bool = False
    money_enabled: bool = True
    health_enabled: bool = True
    feeds_enabled: bool = True
    briefings_enabled: bool = True
    developer_enabled: bool = False
    gitlab_token: str = ""
    github_token: str = ""
    profiles: tuple[str, ...] = ()
    #: `[transcription] model`; empty is no transcription. `suggested_speech_model`
    #: is what a first run starts from.
    speech_model: str = DEFAULT_SPEECH_MODEL
    # The VPN for web reads: `[vpn]`'s settings (`VPN_SETTINGS`) and its two
    # keys, all kept while it is off.
    vpn_enabled: bool = False
    vpn_provider: str = ""
    vpn_uses: tuple[str, ...] = field(default_factory=lambda: _vpn_parts())
    vpn_all_sites: bool = False
    vpn_hosts: tuple[str, ...] = ()
    vpn_direct_hosts: tuple[str, ...] = ()
    vpn_when_down: str = "direct"
    vpn_countries: tuple[str, ...] = ()
    vpn_cities: tuple[str, ...] = ()
    vpn_relays: tuple[str, ...] = ()
    vpn_owned_only: bool = False
    vpn_exits: dict[str, list[str] | dict[str, str]] = field(default_factory=dict)
    vpn_host_exits: dict[str, str] = field(default_factory=dict)
    vpn_address: str = ""
    #: "custom" only: the server as IPv4:port, and its public key.
    vpn_endpoint: str = ""
    vpn_public_key: str = ""
    vpn_private_key: str = ""
    vpn_preshared_key: str = ""
    # Generated, and carried forward on a re-run.
    session_secret: str = ""
    browser_api_token: str = ""
    browser_vnc_password: str = ""
    #: The host port Lima forwards to this VM (host.env's LOCAL_FORWARD_PORT,
    #: which only the Mac writes), 0 off the local VM. Read, never asked, and
    #: written nowhere: it only holds a `local` hostname to that port.
    forwarded_port: int = 0
    #: The Mac app's VM (host.env's ISTOTA_DESKTOP_APP=1, which only the Mac
    #: writes). Read, never asked, written nowhere: under `local` ingress it
    #: adds the app's login codes to the login methods.
    desktop_app: bool = False

    @property
    def disabled_modules(self) -> list[str]:
        return sorted(
            module
            for field_name, module, _question in _OPT_OUT_MODULES
            if not getattr(self, field_name)
        )

    @property
    def uses_nextcloud(self) -> bool:
        return bool(self.nextcloud_url)

    @property
    def workspace_is_mount(self) -> bool:
        """The workspace is the bot's Nextcloud files, on the rclone mount."""
        return self.uses_nextcloud and self.workspace == "mount"

    @property
    def storage(self) -> str:
        """host.env's STORAGE: what the VM provides at /mnt/shared, if anything."""
        if self.workspace_is_mount:
            return "nextcloud"
        return "host-folder" if self.host_folder else "local"

    @property
    def mounted_workspace(self) -> bool:
        return self.storage != "local"

    @property
    def public_scheme(self) -> str:
        return "http" if self.ingress == "local" else "https"

    @property
    def web_auth(self) -> list[str]:
        methods = []
        if self.desktop_app and self.ingress == "local":
            methods.append("local_code")
        if self.uses_nextcloud and self.oauth_client_id:
            methods.append("nextcloud")
        if self.email_login or methods in ([], ["local_code"]):
            methods.append("email")
        return methods

    @property
    def compose_profiles(self) -> list[str]:
        chosen = set(self.profiles)
        if self.location_enabled:
            chosen.add("location")
        return [name for name in CONTAINER_PROFILES if name in chosen]


#: Under this much memory a first run starts from the smaller speech model. The
#: large one runs only with 2.3 GiB free, and on a 4 GiB machine that leaves 1.7
#: for the system, the stack and the tasks. A machine sold as 6 GiB reports a
#: little less, and gets the large one.
SPEECH_SMALL_MACHINE_GIB = 5.5


def suggested_speech_model() -> str:
    """The speech model a first run preselects, by this machine's memory."""
    from .skills.whisper.models import get_total_memory_gb  # noqa: PLC0415

    try:
        small = get_total_memory_gb() < SPEECH_SMALL_MACHINE_GIB
    except Exception:  # noqa: BLE001 - a default, whatever keeps psutil from answering
        return DEFAULT_SPEECH_MODEL
    return local_models.COHERE_NANO.name if small else DEFAULT_SPEECH_MODEL


#: `[vpn]`'s settings beside `enabled`, in the order they are written. Each is
#: the answers field of that name with `vpn_` before it.
VPN_SETTINGS = (
    "provider", "uses", "all_sites", "hosts", "direct_hosts", "when_down",
    "countries", "cities", "relays", "address", "endpoint", "public_key",
)
#: `[vpn]`'s other settings. Nothing asks for them: a re-run writes them back as they were.
VPN_KEPT = ("owned_only", "exits", "host_exits")
#: The answers field that holds each key, by its secret file.
VPN_KEY_FIELDS = {
    "istota_vpn_wireguard_private_key": "vpn_private_key",
    "istota_vpn_wireguard_preshared_key": "vpn_preshared_key",
}


def _vpn_parts() -> tuple[str, ...]:
    from .config import VPN_PARTS  # noqa: PLC0415 - keep the import graph lean

    return VPN_PARTS


def vpn_table(a: ContainerAnswers) -> dict:
    """`[vpn]` for these answers, empty when nothing about a VPN was answered.

    ``uses`` and ``when_down`` have a default that is not empty. Each is left out
    when it is that default, and written otherwise, empty included."""
    table: dict = {}
    for name in VPN_SETTINGS:
        value = getattr(a, f"vpn_{name}")
        if name == "uses":
            written = set(value) != set(_vpn_parts())
        elif name == "when_down":
            written = value != ContainerAnswers.vpn_when_down
        else:
            written = bool(value)
        if written:
            table[name] = list(value) if isinstance(value, tuple) else value
    for name in VPN_KEPT:
        if getattr(a, f"vpn_{name}"):
            table[name] = getattr(a, f"vpn_{name}")
    if not (a.vpn_enabled or table):
        return {}
    return {"enabled": a.vpn_enabled, **table}


def set_vpn_provider(a: ContainerAnswers, provider: str) -> None:
    """Name the VPN's provider, forgetting what belonged to another one: its
    keys, address and servers, and an exit setting the new one has no use for."""
    provider = provider.strip()
    if provider == a.vpn_provider:
        return
    if a.vpn_provider:
        a.vpn_address = a.vpn_endpoint = a.vpn_public_key = ""
        a.vpn_private_key = a.vpn_preshared_key = ""
        a.vpn_relays = ()
    a.vpn_provider = provider
    _drop_unused_vpn_exit(a)


def _drop_unused_vpn_exit(a: ContainerAnswers) -> None:
    """Forget the exit settings the VPN's provider has no use for."""
    from .config import VPN_EXITS_PROVIDER  # noqa: PLC0415 - keep the import graph lean

    if a.vpn_provider != VPN_EXITS_PROVIDER:
        a.vpn_owned_only = False
    if a.vpn_provider == "custom":
        a.vpn_countries = a.vpn_cities = a.vpn_relays = ()
    elif a.vpn_provider == "windscribe":
        a.vpn_countries = ()


def native_provider_choice(a: ContainerAnswers) -> tuple[str, str, str]:
    """``(id, kind, base_url)`` of the provider native uses; empty when none.

    A built-in id needs no kind or URL. Another id is the operator's own, with
    its kind (``openai_compat`` when unset) and base URL. With no id, a base URL
    names the provider the way ``config.LEGACY_PROVIDER_SOURCES`` reads a
    legacy ``[brain.native] base_url``: a built-in by its host, else an own
    provider called ``native``.
    """
    from istota.llm.providers import BUILTIN_PROVIDERS, implied_provider_id  # noqa: PLC0415

    provider_id = a.native_provider.strip()
    base_url = a.native_base_url.strip()
    if not provider_id and base_url:
        provider_id = implied_provider_id(base_url)
    if not provider_id:
        return "", "", ""
    if provider_id in BUILTIN_PROVIDERS:
        kind, builtin_url = BUILTIN_PROVIDERS[provider_id]
        return provider_id, kind, builtin_url
    return provider_id, a.native_provider_kind.strip() or "openai_compat", base_url


def native_tier_models(a: ContainerAnswers) -> dict[str, str]:
    """The tiers that were given a model, tier to model."""
    models = {tier: getattr(a, tier_field(tier)).strip() for tier, _use in MODEL_TIERS}
    return {tier: model for tier, model in models.items() if model}


def _clear_native_models(a: ContainerAnswers) -> None:
    """Forget the main model and the tiers': ids of the provider before."""
    a.native_model = ""
    for tier, _use in MODEL_TIERS:
        setattr(a, tier_field(tier), "")


def native_key_file(a: ContainerAnswers) -> str:
    """The stack secret file native's key goes in, or "" for an operator's own
    provider, whose key stays inline in config.toml."""
    from istota.llm.providers import BUILTIN_PROVIDERS, provider_key_variable  # noqa: PLC0415

    provider_id, _kind, _url = native_provider_choice(a)
    if a.brain_kind != "native" or provider_id not in BUILTIN_PROVIDERS:
        return ""
    return provider_key_variable(provider_id).lower()


def _native_payload_url(a: ContainerAnswers) -> str:
    """The base URL the web setup's draft carries for native's provider: a
    built-in's preset, or an own provider's URL."""
    provider_id, _kind, base_url = native_provider_choice(a)
    if provider_id == "anthropic":
        return DEFAULT_ANTHROPIC_BASE_URL
    if provider_id == "openrouter":
        return DEFAULT_OPENROUTER_BASE_URL
    return base_url


def cli_auth_answer(a: ContainerAnswers) -> str:
    """`[brain.claude_code] auth` for these answers: the token wins, then the
    key, else unset (derived per process from the environment)."""
    if a.brain_kind == "native":
        return ""
    if a.claude_code_oauth_token:
        return "subscription"
    if a.anthropic_api_key:
        return "api_key"
    return ""


def _anthropic_key_file_value(a: ContainerAnswers) -> str:
    if native_key_file(a) == "istota_provider_anthropic_api_key":
        return a.native_api_key
    return a.anthropic_api_key if cli_auth_answer(a) == "api_key" else ""


def container_secret_values(a: ContainerAnswers) -> dict[str, str]:
    """Every file under ``secrets/``, name to content, empty when unused."""
    values = {
        # Legacy: read through `config.LEGACY_PROVIDER_SOURCES` for one
        # release; the CLI's key is the anthropic provider's file now. An
        # empty value keeps a non-empty file.
        "anthropic_api_key": "",
        "claude_code_oauth_token": (
            a.claude_code_oauth_token if a.brain_kind != "native" else ""
        ),
        # Legacy: kept as it is (an empty value keeps a non-empty file).
        "istota_brain_native_api_key": "",
        "istota_nextcloud_app_password": a.nextcloud_app_password if a.uses_nextcloud else "",
        "istota_web_oauth2_client_secret": (
            a.oauth_client_secret if "nextcloud" in a.web_auth else ""
        ),
        "istota_web_session_secret_key": a.session_secret,
        "istota_email_imap_password": a.imap_password if a.email_enabled else "",
        "istota_caldav_password": (
            a.caldav_password if a.caldav_url and not a.uses_nextcloud else ""
        ),
        "istota_developer_gitlab_token": a.gitlab_token if a.developer_enabled else "",
        "istota_developer_github_token": a.github_token if a.developer_enabled else "",
        # Asked by no question here: the SMTP password falls back to the IMAP
        # one, and the rest are written by an operator or by
        # `istota migrate import-bare-metal`. A re-run keeps a non-empty file.
        "istota_email_smtp_password": "",
        "istota_sms_telnyx_api_key": "",
        "istota_sms_telnyx_public_key": "",
        "istota_sms_telnyx_messaging_profile_id": "",
        "istota_google_workspace_client_secret": "",
        "istota_servarr_sonarr_api_key": "",
        "istota_servarr_radarr_api_key": "",
        "istota_servarr_lidarr_api_key": "",
        "istota_servarr_prowlarr_api_key": "",
        "istota_sms_twilio_auth_token": "",
        "istota_sms_twilio_api_key_sid": "",
        "istota_sms_twilio_api_key_secret": "",
        "istota_whatsapp_access_token": "",
        "istota_whatsapp_app_secret": "",
        "istota_whatsapp_verify_token": "",
        "istota_brain_native_extra_headers": "",
        "istota_provider_anthropic_api_key": _anthropic_key_file_value(a),
        "istota_provider_anthropic_extra_headers": "",
        "istota_provider_openrouter_api_key": (
            a.native_api_key if native_key_file(a) == "istota_provider_openrouter_api_key" else ""
        ),
        "istota_provider_openrouter_extra_headers": "",
        "istota_anthropic_listing_key": a.anthropic_listing_key,
        "istota_browser_api_token": a.browser_api_token,
        "istota_browser_vnc_password": a.browser_vnc_password,
        "istota_vpn_wireguard_private_key": a.vpn_private_key,
        "istota_vpn_wireguard_preshared_key": a.vpn_preshared_key,
        "istota_cloudflare_tunnel_token": "",
    }
    assert tuple(values) == SECRET_NAMES
    return values


def sender_match_answer(a: ContainerAnswers) -> str:
    """The `[email] confirm_sender_match` to write, "" to leave the key out."""
    from .config import next_sender_match  # noqa: PLC0415 - keep the import graph lean

    return next_sender_match(a.authserv_id, a.prior_sender_match, a.prior_authserv_id)


def sender_match_lines(a: ContainerAnswers) -> tuple[str, ...]:
    """What the terminal says the answers do with mail from a user's own address."""
    answer = sender_match_answer(a)
    if answer == "verify":
        return (
            f"  Mail that claims to be from you runs when {a.authserv_id} says it passed",
            "  the check. Anything else waits for your yes.",
        )
    if answer == "gate" and a.authserv_id:
        return (
            "  Not changed: every mail that claims to be from you waits for your yes,",
            "  because this config has confirm_sender_match set to gate. To run mail that",
            f"  {a.authserv_id} says passed the check, set it to verify under [email] in",
            "  config.toml or Admin > Configuration.",
        )
    if answer == "gate":
        return (
            "  Every mail that claims to be from you waits for your yes before it runs.",
            "  The question goes where your alerts go, or to your own address when that",
            "  reaches nobody, and you answer it signed in to the web page. Entering the",
            "  authserv-id ends the questions for mail that passes the check.",
        )
    return (
        "  Not changed: mail from your own address is trusted on its From: line",
        "  alone, because this config has confirm_sender_match off or not set. To",
        "  have such mail wait for your yes, set it under [email] in config.toml or",
        '  Admin > Configuration: confirm_sender_match = "gate"',
    )


#: `[email]`'s settings that nothing here asks for: a re-run writes them back
#: as they were.
EMAIL_KEPT = ("catchall_domain", "send_as", "shared_address", "alias")
#: Those that are about the domain of `bot_email`, so another one drops them.
EMAIL_DOMAIN_KEPT = ("catchall_domain", "send_as")


def _mail_domain(a: ContainerAnswers) -> str:
    from .config import EmailConfig  # noqa: PLC0415 - keep the import graph lean

    return EmailConfig(bot_email=a.bot_email or a.imap_user).bot_domain if a.email_enabled else ""


def kept_email_settings(a: ContainerAnswers) -> dict:
    """The `EMAIL_KEPT` settings these answers write back."""
    kept = copy.deepcopy({name: a.email_kept[name] for name in EMAIL_KEPT if name in a.email_kept})
    domain = _mail_domain(a)
    if not domain or domain != a.prior_mail_domain:
        for name in EMAIL_DOMAIN_KEPT:
            kept.pop(name, None)
    if not domain:
        kept.pop("shared_address", None)
    return kept


def ends_catchall(a: ContainerAnswers) -> bool:
    """Whether these answers turn catch-all mode off, by another mail domain or none."""
    return a.email_kept.get("catchall_domain") is True and "catchall_domain" not in kept_email_settings(a)


def shows_bot_address(a: ContainerAnswers) -> bool:
    """Whether mail sent as another address will still name the bot's own."""
    kept = kept_email_settings(a)
    return kept.get("catchall_domain") is True and kept.get("send_as") == "header"


def _load_kept_email(table: dict) -> tuple[EmailConfig, list[str]]:
    """`[email]` as the loader reads ``table``, and why it replaces an `EMAIL_KEPT` setting."""
    from .config import config_from_document  # noqa: PLC0415 - keep the import graph lean
    from .config_mapper import collect_problems  # noqa: PLC0415

    with collect_problems(log=False) as problems:
        loaded = config_from_document({"email": table}).email
    return loaded, [
        problem["message"] for problem in problems
        if problem["kind"] == "discarded" and problem["path"][0] == "email" and problem["path"][1] in EMAIL_KEPT
    ]


def mail_site(a: ContainerAnswers) -> tuple[str, str]:
    """The name these answers serve the install at to the public, and its tunnel."""
    if serves_public_address(a):
        return a.public_hostname, a.tunnel
    return ("", "") if a.ingress == "local" else (a.hostname, "")


def set_email_provider(a: ContainerAnswers, provider_id: str) -> None:
    """Name who hosts the mailbox, and fill in the connection settings known for it."""
    from .mail.providers import UNSET, fields_after_choice  # noqa: PLC0415 - keep the import graph lean

    provider_id = provider_id.strip()
    current = {name: getattr(a, name) for name in UNSET}
    for name, value in fields_after_choice(a.email_provider, provider_id, current).items():
        setattr(a, name, value)
    a.email_provider = provider_id


def serves_public_address(a: ContainerAnswers) -> bool:
    """Whether ``a`` has a public name and is an install that may: the
    entrypoint and nginx take one with `local` ingress alone, and the loader
    beside a loopback hostname alone."""
    from .config import is_loopback_hostname  # noqa: PLC0415 - keep the import graph lean

    try:
        return bool(a.public_hostname) and a.ingress == "local" and is_loopback_hostname(a.hostname)
    except ValueError:
        return False


def ended_public_address(a: ContainerAnswers) -> str | None:
    """What these answers do to a public address they cannot keep, or None."""
    if not a.public_hostname or serves_public_address(a):
        return None
    text = (
        f"The public address https://{a.public_hostname} is turned off: this install is now "
        f"served at {a.hostname} itself."
    )
    if a.tunnel:
        text += (
            " Its tunnel's token stays in the stack's secrets, unused, until "
            "`istota-stack public-address off --forget-token`."
        )
    return text


def container_config_document(a: ContainerAnswers, *, inline_credentials: bool) -> dict:
    """The container ``config.toml`` as a document (pure).

    Only what the answers decide, plus the container's fixed layout; every
    other key is left to the dataclass default, which is the only default.

    ``inline_credentials`` is the run without ``--vm-dir``: there is no
    secrets directory for compose to mount, so a credential with a config key
    is written into the file instead. The two Claude Code credentials have no
    config key and are never inlined.
    """
    secret = container_secret_values(a)

    def credential(name: str) -> bool:
        return inline_credentials and bool(secret[name])

    doc: dict = {
        "bot_name": a.bot_name,
        "db_path": CONTAINER_DB_PATH,
        "workspace_path": (
            CONTAINER_NEXTCLOUD_WORKSPACE if a.mounted_workspace else CONTAINER_LOCAL_WORKSPACE
        ),
        "temp_dir": CONTAINER_TEMP_DIR,
        "security": {"sandbox_enabled": True, "skill_proxy_enabled": True},
    }
    if a.mounted_workspace:
        # A real mount, so `runtime.mount_liveness` and the backup's mount
        # guard have something to check.
        doc["workspace_mount_path"] = CONTAINER_NEXTCLOUD_WORKSPACE

    brain: dict = {"kind": a.brain_kind}
    if a.brain_kind == "native":
        provider_id, kind, base_url = native_provider_choice(a)
        brain["native"] = {"provider": provider_id, "model": a.native_model}
        key_file = native_key_file(a)
        if key_file:
            if credential(key_file):
                doc["providers"] = {provider_id: {"api_key": secret[key_file]}}
        elif provider_id:
            # An operator's own provider: compose declares secrets by fixed
            # name, so its key is inline in the 0600 config.
            own = {"kind": kind, "base_url": base_url}
            if a.native_api_key:
                own["api_key"] = a.native_api_key
            doc["providers"] = {provider_id: own}
        # A tier with no target runs native's own model, so only a different
        # one is written.
        tiers = {
            tier: {provider_id: model}
            for tier, model in native_tier_models(a).items() if model != a.native_model
        }
        if tiers:
            doc["models"] = {"aliases": tiers}
    else:
        auth = cli_auth_answer(a)
        if auth:
            brain["claude_code"] = {"auth": auth}
        if auth == "api_key" and credential("istota_provider_anthropic_api_key"):
            doc["providers"] = {"anthropic": {"api_key": secret["istota_provider_anthropic_api_key"]}}
    doc["brain"] = brain

    if a.uses_nextcloud:
        nextcloud = {
            "url": a.nextcloud_url,
            "username": a.nextcloud_username,
            "dav_prefix": a.nextcloud_dav_prefix,
            "auto_share_bot_dir": a.nextcloud_auto_share_bot_dir,
        }
        if credential("istota_nextcloud_app_password"):
            nextcloud["app_password"] = secret["istota_nextcloud_app_password"]
        doc["nextcloud"] = nextcloud
        talk: dict = {"enabled": a.talk_enabled, "bot_username": a.nextcloud_username}
        if a.talk_enabled and "signaling" in a.compose_profiles:
            talk["signaling"] = {"enabled": True, "url": CONTAINER_SIGNALING_URL}
        doc["talk"] = talk
    else:
        doc["talk"] = {"enabled": False}
        if a.caldav_url:
            caldav = {"url": a.caldav_url, "username": a.caldav_username}
            if credential("istota_caldav_password"):
                caldav["password"] = secret["istota_caldav_password"]
            doc["caldav"] = caldav

    email: dict = {"enabled": a.email_enabled}
    if a.email_enabled:
        if a.email_provider:
            email["provider"] = a.email_provider
        email.update({
            "imap_host": a.imap_host,
            "imap_port": a.imap_port,
            "imap_user": a.imap_user,
            "smtp_host": a.smtp_host or a.imap_host,
            "smtp_port": a.smtp_port,
            "bot_email": a.bot_email or a.imap_user,
        })
        if credential("istota_email_imap_password"):
            email["imap_password"] = secret["istota_email_imap_password"]
        if a.authserv_id:
            email["authserv_id"] = a.authserv_id
        if sender_match_answer(a):
            email["confirm_sender_match"] = sender_match_answer(a)
    email.update(kept_email_settings(a))
    doc["email"] = email

    doc["location"] = {"enabled": a.location_enabled}
    if "browser" in a.compose_profiles:
        doc["browser"] = {"enabled": True, "api_url": CONTAINER_BROWSER_API_URL}
    if "whatsapp-baileys" in a.compose_profiles:
        doc["whatsapp"] = {"enabled": True, "provider": "baileys"}
    vpn = vpn_table(a)
    if vpn:
        doc["vpn"] = vpn
    if a.speech_model != DEFAULT_SPEECH_MODEL:
        doc["transcription"] = {"model": a.speech_model}

    if a.developer_enabled:
        developer = {
            "enabled": True,
            "repos_dir": CONTAINER_REPOS_DIR,
            **{f"{forge.binary}_bin_path": f"{CONTAINER_FORGE_DIR}/{forge.binary}" for forge in FORGES},
            "devbox_proxy_socket_dir": CONTAINER_DEVBOX_CRED_DIR,
            "container": {"exec_socket_dir": CONTAINER_DEVBOX_EXEC_DIR},
        }
        if credential("istota_developer_gitlab_token"):
            developer["gitlab_token"] = secret["istota_developer_gitlab_token"]
        if credential("istota_developer_github_token"):
            developer["github_token"] = secret["istota_developer_github_token"]
        doc["developer"] = developer

    web: dict = {
        "enabled": True,
        "port": CONTAINER_WEB_PORT,
        "auth": a.web_auth,
        "trusted_proxy_hops": INGRESS_HOPS[a.ingress],
        # The web service is the only holder of its key (`/data/.web_token_key`,
        # generated by the entrypoint), so encrypted storage costs nothing here.
        "token_storage": "encrypted",
    }
    if credential("istota_web_session_secret_key"):
        web["session_secret_key"] = secret["istota_web_session_secret_key"]
    if "nextcloud" in a.web_auth:
        public = (a.nextcloud_public_url or a.nextcloud_url).rstrip("/")
        internal = a.nextcloud_url.rstrip("/")
        web.update({
            "oauth2_provider": public,
            "oauth2_client_id": a.oauth_client_id,
            "oauth2_token_endpoint": f"{internal}/index.php/apps/oauth2/api/v1/token",
            "oauth2_userinfo_endpoint": f"{internal}/ocs/v2.php/cloud/user?format=json",
            "oauth2_redirect_uri": f"{a.public_scheme}://{a.hostname}/istota/callback",
        })
        if credential("istota_web_oauth2_client_secret"):
            web["oauth2_client_secret"] = secret["istota_web_oauth2_client_secret"]
    doc["web"] = web
    doc["site"] = {"hostname": a.hostname}
    if serves_public_address(a):
        doc["site"]["public_hostname"] = a.public_hostname
        if a.tunnel:
            doc["site"]["tunnel"] = a.tunnel
    if a.ingress == "local":
        doc["scheduler"] = {"cron_max_staleness_minutes": LOCAL_CRON_MAX_STALENESS_MINUTES}

    user: dict = {"display_name": a.display_name or a.user_id}
    # Left out, not "UTC", when nobody chose one (#978).
    if a.timezone:
        user["timezone"] = a.timezone
    if a.user_email:
        user["email_addresses"] = [a.user_email]
    if a.disabled_modules:
        user["disabled_modules"] = a.disabled_modules
    doc["users"] = {a.user_id: user}
    return doc


def render_container_config(a: ContainerAnswers, *, inline_credentials: bool) -> str:
    """The container ``config.toml`` text (pure)."""
    from istota import apply  # noqa: PLC0415

    header = apply.setup_config_header(inline_credentials=inline_credentials)
    return header + toml_write.dumps(container_config_document(a, inline_credentials=inline_credentials))


#: What compose publishes for a port slot nginx does not listen on in this
#: mode: an ephemeral port on loopback, since compose has no way to leave one of
#: the two `ports:` entries out.
UNUSED_PUBLISH = "127.0.0.1::{port}"


#: The certificate sources that terminate TLS on the proxied listener.
#: `self-signed` is made once by provision.sh for the reverse proxy to pin.
PROXIED_TLS_SOURCES = ("self-signed", "files")


def tls_cert_source(a: ContainerAnswers) -> str:
    """Where nginx's certificate comes from: `acme` or `files` for `direct`,
    `self-signed`, `files` or nothing for `proxied`, nothing for `local`."""
    if a.ingress == "direct":
        return a.tls_cert_source if a.tls_cert_source in ("acme", "files") else "acme"
    if a.ingress == "proxied" and a.tls_cert_source in PROXIED_TLS_SOURCES:
        return a.tls_cert_source
    return ""


def nginx_publish(a: ContainerAnswers) -> tuple[str, str]:
    """The two compose port specs for nginx: the plain-HTTP slot and the TLS slot.

    `direct` listens on both, on every address. `proxied` listens on one
    private address, on the TLS slot when it terminates TLS itself (files) and
    the plain slot otherwise. `local` listens on loopback at the hostname's port.
    """
    if a.ingress == "direct":
        return "80:80", "443:443"
    if a.ingress == "proxied":
        listen = f"{a.listen_addr}:{a.listen_port or 8080}"
        if tls_cert_source(a) in PROXIED_TLS_SOURCES:
            return UNUSED_PUBLISH.format(port=80), f"{listen}:443"
        return f"{listen}:80", UNUSED_PUBLISH.format(port=443)
    return f"127.0.0.1:{local_publish_port(a.hostname)}:80", UNUSED_PUBLISH.format(port=443)


#: Where `local` ingress publishes nginx when the hostname names no port.
DEFAULT_LOCAL_PORT = 8080


def local_publish_port(hostname: str) -> str:
    """The port `local` ingress publishes nginx on: the hostname's, else 8080."""
    _, _, port = hostname.rpartition(":")
    return port if port.isdigit() else str(DEFAULT_LOCAL_PORT)


def local_address(port: int) -> str:
    """The `local` hostname that publishes on ``port``."""
    return f"localhost:{port}"


def stack_domain(a: ContainerAnswers) -> str:
    """``DOMAIN`` for these answers: the hostname, without a public port behind TLS.

    Certbot and the self-signed certificate take a bare name. `local` keeps the
    port, which nginx strips and the local VM's scripts read back.
    """
    if a.ingress == "local":
        return a.hostname
    name, sep, port = a.hostname.rpartition(":")
    return name if sep and port.isdigit() else a.hostname


def stack_env_values(a: ContainerAnswers) -> dict[str, str]:
    """The compose ``.env`` keys the wizard owns: stack-level, never istota config."""
    plain, tls = nginx_publish(a)
    return {
        "COMPOSE_PROJECT_NAME": "istota",
        "COMPOSE_PROFILES": ",".join(a.compose_profiles),
        "DOMAIN": stack_domain(a),
        "ISTOTA_SECRETS_DIR": "./secrets",
        "NGINX_PUBLISH": plain,
        "NGINX_PUBLISH_TLS": tls,
        "ISTOTA_WEB_INSECURE_COOKIES": web_insecure_cookies(a.ingress),
    }


def web_insecure_cookies(ingress: str) -> str:
    """``.env``'s ISTOTA_WEB_INSECURE_COOKIES for an ingress mode.

    `local` is plain http on loopback: Secure protects nothing there, and
    Safari and WKWebView drop a Secure cookie from http://localhost. Derived on
    every run, so a move off `local` writes 0 again.
    """
    return "1" if ingress == "local" else "0"


#: The remote's name in the ``rclone.conf`` setup stages, and ``host.env``'s
#: ``RCLONE_REMOTE``, which the VM's mount unit reads.
RCLONE_REMOTE = "nextcloud"


def host_env_values(a: ContainerAnswers) -> dict[str, str]:
    """The ``host.env`` keys: what the VM's provisioning reads, and what the nginx
    and daemon containers read for the ingress mode."""
    return {
        "STORAGE": a.storage,
        "INGRESS": a.ingress,
        "DOMAIN": stack_domain(a),
        "TLS_CERT_SOURCE": tls_cert_source(a),
        "UPSTREAM_PROXY": a.upstream_proxy,
        "LISTEN_ADDR": a.listen_addr,
        "LISTEN_PORT": str(a.listen_port or ""),
        "RCLONE_REMOTE": RCLONE_REMOTE if a.workspace_is_mount else "",
    }


_STACK_ENV_HEADER = (
    "# Compose settings for this stack. `istota setup` updates the keys it owns\n"
    "# and keeps every other line. istota's own configuration is\n"
    "# /data/config/config.toml on the state volume; its credentials are the\n"
    "# files under secrets/.\n"
)
_HOST_ENV_HEADER = (
    "# Host settings for this install, read by host/provision.sh for the mount,\n"
    "# firewall and certificate units. `istota setup` updates the keys it owns.\n"
)


def merge_env_text(existing: str, owned: dict[str, str], header: str) -> str:
    """``existing`` with each owned key set, every other line kept as it was.

    The operator owns the file: a browser limit or a bundled-service password
    they added survives a re-run. An owned key that is missing is appended.
    """
    if any("\n" in value or "\r" in value for value in owned.values()):
        raise SetupError("A value for the stack's .env contains a newline.")
    lines = existing.splitlines() if existing else header.splitlines()
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if "=" in line and not line.lstrip().startswith("#") and key in owned:
            if key in seen:
                continue
            out.append(f"{key}={owned[key]}")
            seen.add(key)
        else:
            out.append(line)
    out.extend(f"{key}={value}" for key, value in owned.items() if key not in seen)
    return "\n".join(out) + "\n"


def _host_env_value(text: str, key: str) -> str:
    """One key of ``host.env`` as provision.sh's ``host_env`` reads it: the
    last non-empty value wins, and the file is never executed."""
    value = ""
    for line in text.splitlines():
        name, sep, rest = line.partition("=")
        if sep and name == key and rest:
            value = rest
    return value


def current_storage(vm_dir: Path | None) -> str:
    """host.env's STORAGE as it stands before a setup run, or ``""``."""
    if vm_dir is None or not (vm_dir / "host.env").is_file():
        return ""
    return _host_env_value((vm_dir / "host.env").read_text(encoding="utf-8"), "STORAGE")


def forwarded_port(vm_dir: Path | None) -> int:
    """host.env's LOCAL_FORWARD_PORT, the host port Lima forwards to this VM,
    or 0 when there is none or it is not a port."""
    if vm_dir is None or not (vm_dir / "host.env").is_file():
        return 0
    value = _host_env_value((vm_dir / "host.env").read_text(encoding="utf-8"), "LOCAL_FORWARD_PORT")
    if not (value.isascii() and value.isdigit()) or value.startswith("0") or int(value) > 65535:
        return 0
    return int(value)


def desktop_app(vm_dir: Path | None) -> bool:
    """host.env's ISTOTA_DESKTOP_APP: the Mac app's VM, written by the Mac's
    ``create --appliance``."""
    if vm_dir is None or not (vm_dir / "host.env").is_file():
        return False
    return _host_env_value((vm_dir / "host.env").read_text(encoding="utf-8"), "ISTOTA_DESKTOP_APP") == "1"


class PriorConfigUnreadable(SetupError):
    """The stack's config.toml exists but does not parse."""


def prior_user_ids(doc: dict, admins_path: Path) -> list[str]:
    """Every id with both a line in the admins file and a ``[users.<id>]``
    block: the user a re-run keeps when there is exactly one."""
    from .config import load_admin_users  # noqa: PLC0415

    if not admins_path.is_file():
        return []
    users = doc.get("users")
    if not isinstance(users, dict):
        return []
    admins = load_admin_users(str(admins_path))
    return sorted(user_id for user_id in users if user_id in admins)


def _env_file_values(path: Path) -> dict[str, str]:
    """A ``KEY=value`` file as ``_host_env_value`` reads one, every key."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    values: dict[str, str] = {}
    for line in text.splitlines():
        name, sep, rest = line.partition("=")
        if sep and not name.lstrip().startswith("#") and rest:
            values[name.strip()] = rest
    return values


def _prior_tier_models(aliases: dict, provider_id: str) -> dict[str, str]:
    """The model each tier has on native's provider, as `model[:effort]`.

    Read as the brain reads them. A target with an effort and no model is not
    a choice setup offers, so a re-run sets it back like any other setting no
    question covers.
    """
    from istota.brain._resolve import alias_keys  # noqa: PLC0415
    from istota.brain._roles import parse_alias_overrides  # noqa: PLC0415

    parsed = parse_alias_overrides(aliases, log=False)
    keys = alias_keys("native", provider_id, provider_id)
    models = {}
    for tier, _use in MODEL_TIERS:
        target = parsed.target_in(tier, keys)
        if target is not None and target.model:
            models[tier] = f"{target.model}:{target.effort}" if target.effort else target.model
    return models


def _prior_public_address(a: ContainerAnswers, site: dict, config_name: str) -> None:
    """`[site] public_hostname` and `tunnel` into ``a``, for a re-run to keep.

    One the daemon does not start with is refused: written back it would still
    stop the stack, and dropped it would end the address with no word said.
    """
    from .config import public_hostname_refusal  # noqa: PLC0415 - keep the import graph lean

    name, tunnel = site.get("public_hostname", ""), site.get("tunnel", "")
    problem = None
    if not isinstance(name, str) or not isinstance(tunnel, str):
        problem = "[site] public_hostname and tunnel must be strings"
    elif name and public_hostname_refusal(name):
        problem = f"[site] public_hostname is {name!r}: {public_hostname_refusal(name)}"
    if problem:
        raise SetupError(
            f"{config_name}: {problem}. Correct it with `istota-stack public-address set`, or remove it "
            "with `istota-stack public-address off`, then re-run setup."
        )
    a.public_hostname, a.tunnel = name, tunnel


def prior_answers(data_dir: Path, vm_dir: Path | None) -> ContainerAnswers | None:
    """What the stack's current files say, or None when there is no config.toml.

    The inverse of ``container_config_document``, ``host_env_values``,
    ``stack_env_values`` and ``container_secret_values`` for what those write;
    the config is authoritative. A value setup cannot write is refused by name
    rather than mapped to a default, so a re-run cannot quietly change it.
    Raises ``PriorConfigUnreadable`` for a config that does not parse.
    """
    import tomli  # noqa: PLC0415

    config_path = data_dir / "config" / "config.toml"
    if not config_path.is_file():
        return None
    try:
        doc = tomli.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomli.TOMLDecodeError) as exc:
        raise PriorConfigUnreadable(f"{config_path} does not parse ({exc})") from None

    def table(*keys: str) -> dict:
        node = doc
        for key in keys:
            node = node.get(key) if isinstance(node, dict) else None
        return node if isinstance(node, dict) else {}

    def string(node: dict, key: str, default: str = "") -> str:
        value = node.get(key)
        return value if isinstance(value, str) else default

    secrets_dir = vm_dir / "secrets" if vm_dir is not None else None

    def credential(name: str, node: dict, key: str) -> str:
        if secrets_dir is not None:
            value = _read_secret_file(secrets_dir / name)
            if value:
                return value
        return string(node, key)

    def cannot_write(key: str, value: object) -> SetupError:
        return SetupError(
            f"{key} = {value!r} in {config_path.name} is not something setup can write. "
            f"Change it on the admin Configuration page or in config.toml first, "
            f"then re-run setup."
        )

    a = ContainerAnswers()
    a.bot_name = string(doc, "bot_name", a.bot_name)

    brain = table("brain")
    a.brain_kind = string(brain, "kind", "claude_code")
    if a.brain_kind not in _BRAIN_KINDS:
        raise cannot_write("brain.kind", a.brain_kind)
    native = table("brain", "native")
    if a.brain_kind == "native":
        from istota.llm.providers import (  # noqa: PLC0415
            BUILTIN_PROVIDERS,
            implied_provider_id,
            provider_key_variable,
        )

        a.native_model = string(native, "model")
        provider_id = string(native, "provider").strip()
        if provider_id == "openai_compat":
            provider_id = ""
        legacy_url = string(native, "base_url").strip()
        if not provider_id and legacy_url:
            # A config from before providers: read through the transition
            # table's rule, so this run writes the current shape.
            provider_id = implied_provider_id(legacy_url)
        a.native_provider = provider_id
        own = table("providers", provider_id) if provider_id else {}
        if provider_id and provider_id not in BUILTIN_PROVIDERS:
            a.native_provider_kind = string(own, "kind", "openai_compat")
            a.native_base_url = string(own, "base_url") or legacy_url
            a.native_api_key = string(own, "api_key")
        elif provider_id:
            a.native_api_key = credential(
                provider_key_variable(provider_id).lower(), own, "api_key",
            )
        if not a.native_api_key:
            a.native_api_key = credential("istota_brain_native_api_key", native, "api_key")
        for tier, model in _prior_tier_models(table("models", "aliases"), provider_id).items():
            setattr(a, tier_field(tier), model)
    else:
        a.claude_code_oauth_token = credential("claude_code_oauth_token", {}, "")
        # The provider's file, then the legacy one a pre-provider stack holds
        # (`config.LEGACY_PROVIDER_SOURCES`); this run writes the current shape.
        a.anthropic_api_key = (
            credential("istota_provider_anthropic_api_key", table("providers", "anthropic"), "api_key")
            or credential("anthropic_api_key", {}, "")
        )
    if secrets_dir is not None:
        a.anthropic_listing_key = _read_secret_file(secrets_dir / "istota_anthropic_listing_key")

    mounted = "workspace_mount_path" in doc
    nextcloud = table("nextcloud")
    web = table("web")
    a.nextcloud_url = string(nextcloud, "url")
    if a.uses_nextcloud:
        a.nextcloud_username = string(nextcloud, "username", a.nextcloud_username)
        a.nextcloud_dav_prefix = string(nextcloud, "dav_prefix")
        a.nextcloud_auto_share_bot_dir = nextcloud.get("auto_share_bot_dir", True) is not False
        a.nextcloud_app_password = credential("istota_nextcloud_app_password", nextcloud, "app_password")
        a.workspace = "mount" if mounted else "local"
        a.talk_enabled = table("talk").get("enabled", True) is not False
        a.oauth_client_id = string(web, "oauth2_client_id")
        a.nextcloud_public_url = string(web, "oauth2_provider") or a.nextcloud_url
        a.oauth_client_secret = credential(
            "istota_web_oauth2_client_secret", web, "oauth2_client_secret",
        )
    else:
        a.host_folder = mounted
        caldav = table("caldav")
        a.caldav_url = string(caldav, "url")
        a.caldav_username = string(caldav, "username")
        a.caldav_password = credential("istota_caldav_password", caldav, "password")
    auth = web.get("auth")
    if isinstance(auth, list):
        a.email_login = "email" in auth

    email = table("email")
    a.prior_users = frozenset(table("users"))
    a.email_enabled = email.get("enabled") is True
    if a.email_enabled:
        a.prior_sender_match = ""
        a.prior_authserv_id = string(email, "authserv_id").strip()
    if "confirm_sender_match" in email:
        from .config import CONFIRM_SENDER_MATCH_POLICIES  # noqa: PLC0415

        raw = email["confirm_sender_match"]
        named = str(raw).strip().lower()
        named = {"true": "gate", "false": "off"}.get(named, named)
        if named not in CONFIRM_SENDER_MATCH_POLICIES:
            raise cannot_write("email.confirm_sender_match", raw)
        a.prior_sender_match = named
    if a.email_enabled:
        a.email_provider = string(email, "provider")
        a.imap_host = string(email, "imap_host")
        a.imap_user = string(email, "imap_user")
        a.smtp_host = string(email, "smtp_host")
        a.bot_email = string(email, "bot_email")
        a.authserv_id = a.prior_authserv_id
        for key in ("imap_port", "smtp_port"):
            value = email.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                setattr(a, key, value)
        a.imap_password = credential("istota_email_imap_password", email, "imap_password")
    a.email_kept = {name: email[name] for name in EMAIL_KEPT if name in email}
    a.prior_mail_domain = _mail_domain(a)
    if a.email_kept:
        written = {name: email[name] for name in ("enabled", "bot_email") if name in email}
        _loaded, refused = _load_kept_email({**written, **a.email_kept})
        if refused:
            raise SetupError(
                f"{config_path.name}: {refused[0]}. Correct it on the admin Configuration page "
                "or in config.toml first, then re-run setup."
            )

    vpn = table("vpn")
    for name in ("enabled", *VPN_SETTINGS, *VPN_KEPT):
        if name not in vpn:
            continue
        value, blank = vpn[name], getattr(a, f"vpn_{name}")
        if isinstance(blank, tuple):
            readable = isinstance(value, list) and all(isinstance(entry, str) for entry in value)
            wants = "a list of strings"
        elif name == "exits":
            readable = isinstance(value, dict) and all(
                isinstance(written, (list, dict))
                and all(isinstance(text, str) for text in (written.values() if isinstance(written, dict) else written))
                for written in value.values()
            )
            wants = "a table of lists of strings and tables of strings"
        elif name == "host_exits":
            readable = isinstance(value, dict) and all(isinstance(entry, str) for entry in value.values())
            wants = "a table of strings"
        else:
            readable = isinstance(value, type(blank))
            wants = "true or false, without quotes" if isinstance(blank, bool) else "a string"
        if not readable:
            raise SetupError(
                f"[vpn] {name} in {config_path.name} is not {wants}, so setup cannot keep it. "
                f"Correct it on the admin Configuration page or in config.toml first, "
                f"then re-run setup."
            )
        setattr(a, f"vpn_{name}", tuple(value) if isinstance(blank, tuple) else value)
    for secret_name, field_name in VPN_KEY_FIELDS.items():
        setattr(a, field_name, credential(secret_name, {}, ""))

    a.speech_model = string(table("transcription"), "model", a.speech_model).strip()

    a.location_enabled = table("location").get("enabled") is True
    developer = table("developer")
    a.developer_enabled = developer.get("enabled") is True
    if a.developer_enabled:
        a.gitlab_token = credential("istota_developer_gitlab_token", developer, "gitlab_token")
        a.github_token = credential("istota_developer_github_token", developer, "github_token")
    a.hostname = string(table("site"), "hostname", a.hostname)
    _prior_public_address(a, table("site"), config_path.name)

    host_env = _env_file_values(vm_dir / "host.env") if vm_dir is not None else {}
    a.desktop_app = desktop_app(vm_dir)
    if host_env.get("INGRESS"):
        a.ingress = host_env["INGRESS"]
    elif web.get("trusted_proxy_hops") == INGRESS_HOPS["proxied"]:
        a.ingress = "proxied"
    else:
        a.ingress = "local" if "scheduler" in doc else "direct"
    a.tls_cert_source = host_env.get("TLS_CERT_SOURCE", "")
    a.upstream_proxy = host_env.get("UPSTREAM_PROXY", "")
    a.listen_addr = host_env.get("LISTEN_ADDR", "")
    port = host_env.get("LISTEN_PORT", "")
    a.listen_port = int(port) if port.isdigit() else 0

    stack_env = _env_file_values(vm_dir / ".env") if vm_dir is not None else {}
    profiles = [p for p in stack_env.get("COMPOSE_PROFILES", "").split(",") if p]
    unknown = [p for p in profiles if p not in CONTAINER_PROFILES]
    if unknown:
        raise SetupError(
            f"COMPOSE_PROFILES in the stack's .env names {', '.join(unknown)}, which setup "
            f"does not know (it knows {', '.join(CONTAINER_PROFILES)}). Remove it from .env "
            f"first, then re-run setup."
        )
    # `location` follows location.enabled; keep it only where it does not.
    a.profiles = tuple(p for p in profiles if not (p == "location" and a.location_enabled))

    matches = prior_user_ids(doc, config_path.parent / "admins")
    if len(matches) == 1:
        a.user_id = matches[0]
        user = table("users", a.user_id)
        a.display_name = string(user, "display_name", a.user_id)
        a.timezone = string(user, "timezone", a.timezone)
        addresses = user.get("email_addresses")
        if isinstance(addresses, list) and addresses and isinstance(addresses[0], str):
            a.user_email = addresses[0]
        disabled = user.get("disabled_modules")
        if isinstance(disabled, list):
            for field_name, module, _question in _OPT_OUT_MODULES:
                setattr(a, field_name, module not in disabled)
    return a


def render_stack_env(a: ContainerAnswers, existing: str = "") -> str:
    """The compose ``.env`` after this run."""
    return merge_env_text(existing, stack_env_values(a), _STACK_ENV_HEADER)


def render_host_env(a: ContainerAnswers, existing: str = "") -> str:
    """``host.env`` after this run."""
    return merge_env_text(existing, host_env_values(a), _HOST_ENV_HEADER)


def _env_credential(name: str) -> str:
    """A credential for a non-interactive run, from the variable the daemon
    itself reads it from, so no secret ever has to be on the command line."""
    return os.environ.get(name.upper(), "").strip()


#: What the terminal says before asking for the authserv-id. The web setup
#: says the same in its own words, in `StepConnections.svelte`.
AUTHSERV_ID_EXPLANATION = (
    "  Sender check. Anyone can write your address on a mail's From: line, so mail",
    "  from your own address is held for your yes, unless the bot can read your",
    "  mail server's own verdict on it. For that it needs the server's",
    "  authserv-id: the name your mail server writes at the start of the",
    "  Authentication-Results header it adds to every message it receives,",
    "  before the first semicolon.",
    "  To find it, open the raw source of a message this mailbox received",
    "  (\"Show original\" or \"View source\" in most mail apps) and read the",
    "  topmost Authentication-Results line:",
    "      Authentication-Results: mx.example.com; dkim=pass ...; dmarc=pass ...",
    "  Here it is mx.example.com. For Gmail and Google Workspace it is mx.google.com.",
    "  With it, mail that passes your server's check runs, and only the rest is",
    "  held. You can leave it blank and enter it later; until then the bot logs",
    "  the value it sees on the first message that passes.",
)


def _ask_secret_optional(getpass_fn, label: str, *, keeps: bool = False) -> str:
    """A credential the operator may skip: one no-echo read. Enter skips, or
    keeps the stored one when ``keeps`` (the caller keeps it)."""
    _flush_terminal_input()
    hint = "Enter keeps the current one" if keeps else "Enter to skip"
    try:
        return getpass_fn(f"{label} ({hint}): ").strip()
    except EOFError:
        return ""


def _ask_choice(input_fn, prompt: str, choices: tuple[str, ...], default: str, *, out) -> str:
    for attempt in range(3):
        raw = _ask(input_fn, f"{prompt} ({'/'.join(choices)})", default).strip().lower()
        if raw in choices:
            return raw
        if attempt < 2:
            out(f"  Please answer one of {', '.join(choices)}.")
    return default


@dataclass(frozen=True)
class FieldError:
    """One refusal of a set of answers, on the field it is about."""

    #: A ``ContainerAnswers`` attribute name, or ``""`` for the whole form.
    field: str
    message: str


class PayloadError(SetupError):
    """A web payload that cannot become answers: an unknown key, a wrong type,
    a choice with no value it can mean.

    ``answers`` is what the rest of the payload made, with each refused key
    taken as unasked, so a caller can still validate the fields that were
    fine. None when the payload was not an object at all.
    """

    def __init__(self, errors: list[FieldError], answers: "ContainerAnswers | None" = None):
        super().__init__(errors[0].message)
        self.errors = errors
        self.answers = answers


_BRAIN_KINDS = ("claude_code", "native")


def _vpn_errors(a: ContainerAnswers) -> list[FieldError]:
    """Why the VPN could not start with these answers; nothing while it is off.

    The loader's own rules, read from the `[vpn]` table that would be written,
    and the keys, which the loader never sees. No message repeats a key, in
    whichever field it was pasted.
    """
    if not a.vpn_enabled:
        return []
    from .config import VPN_EXITS_PROVIDER, config_from_document, without_wireguard_keys  # noqa: PLC0415 - keep the import graph lean
    from .config_mapper import collect_problems  # noqa: PLC0415
    from .doctor import vpn_needed_keys  # noqa: PLC0415

    with collect_problems(log=False) as problems:
        vpn = config_from_document({"vpn": vpn_table(a)}).vpn
    messages: dict[str, str] = {}
    for problem in problems:
        if problem["kind"] == "discarded" and problem["path"][0] == "vpn":
            messages.setdefault(problem["path"][1], problem["message"])
    found = vpn.problem_and_key()
    if found:
        messages.setdefault(*found)
    if (a.vpn_exits or a.vpn_host_exits) and vpn.provider != VPN_EXITS_PROVIDER:
        messages.setdefault("provider", (
            f"The config names other exits for some websites, which only {VPN_EXITS_PROVIDER} has. "
            f"Remove [vpn] exits and host_exits on the admin Configuration page or in config.toml first"
        ))
    if "owned_only" in messages:
        # No question holds it, and a change of provider drops it.
        messages.setdefault("provider", messages["owned_only"])
    errors = [
        FieldError(f"vpn_{key}", without_wireguard_keys(messages[key]))
        for key in VPN_SETTINGS if key in messages
    ]
    for _variable, secret_name in vpn_needed_keys(vpn):
        field_name = VPN_KEY_FIELDS[secret_name]
        if not getattr(a, field_name):
            which = "private key" if field_name == "vpn_private_key" else "preshared key"
            errors.append(FieldError(
                field_name,
                f"The VPN needs the {which} from the provider's WireGuard configuration "
                f"({secret_name.upper()}).",
            ))
    return errors


def validate_container_answers(a: ContainerAnswers) -> list[FieldError]:
    """Every refusal of ``a``, in the order the terminal wizard asks.

    The one rule set for both front ends: the terminal raises the first error
    as a ``SetupError`` and the web setup shows them all, so the wording here
    is the terminal's. A rule added to only one front end is how two of them
    drift apart.
    """
    errors: list[FieldError] = []

    def refuse(field_name: str, message: str) -> None:
        errors.append(FieldError(field_name, message))

    kept = kept_email_settings(a)
    email, refused = _load_kept_email(
        {"enabled": a.email_enabled, "bot_email": a.bot_email or a.imap_user, **kept},
    ) if kept else (None, [])
    if not a.user_id:
        refuse("user_id", "A user id is required for the first admin (--user).")
    elif email is not None and a.user_id not in a.prior_users:
        from .mail.ownership import user_id_refusal  # noqa: PLC0415 - keep the import graph lean

        taken = user_id_refusal(email, a.user_id)
        if taken:
            refuse("user_id", taken)
    if a.timezone and not is_valid_timezone(a.timezone):
        refuse("timezone", f"'{a.timezone}' is not a valid IANA timezone.")
    if a.ingress not in INGRESS_HOPS:
        refuse("ingress", f"Unknown ingress {a.ingress!r}; use direct, proxied or local.")
    if a.ingress == "proxied":
        if not a.upstream_proxy:
            refuse(
                "upstream_proxy",
                "Proxied ingress needs the upstream proxy's address (--upstream-proxy): "
                "the listener must refuse every other source, or a client can forge "
                "X-Forwarded-For past the login throttle.",
            )
        if not a.listen_addr or a.listen_addr in ("0.0.0.0", "::"):
            refuse("listen_addr", "Proxied ingress listens on one private address, never 0.0.0.0.")
        if not 1 <= a.listen_port <= 65535:
            refuse("listen_port", f"The listen port must be between 1 and 65535, not {a.listen_port}.")
        if a.tls_cert_source not in ("", *PROXIED_TLS_SOURCES):
            refuse(
                "tls_cert_source",
                "Proxied ingress takes a self-signed certificate, files or none, never ACME.",
            )
    if a.ingress == "local" and a.forwarded_port and int(local_publish_port(a.hostname)) != a.forwarded_port:
        refuse(
            "hostname",
            f"This VM's port forward is {a.forwarded_port}; use {local_address(a.forwarded_port)}.",
        )
    from .config import local_login_hosts  # noqa: PLC0415 - keep the import graph lean

    if "local_code" in a.web_auth and not local_login_hosts(a.hostname):
        refuse(
            "hostname",
            f"The Mac app opens Istota at localhost:<port>; use {local_address(a.forwarded_port or DEFAULT_LOCAL_PORT)}.",
        )
    if a.ingress == "direct" and a.tls_cert_source == "self-signed":
        refuse(
            "tls_cert_source",
            "A self-signed certificate is only for proxied ingress, behind a reverse proxy "
            "that pins it; a public client cannot.",
        )
    if a.brain_kind not in _BRAIN_KINDS:
        refuse("brain_kind", f"Unknown model backend {a.brain_kind!r}; use claude_code or native.")
    if a.brain_kind == "native":
        from istota.llm.providers import (  # noqa: PLC0415
            BUILTIN_PROVIDERS,
            PROVIDER_KINDS,
            is_provider_id,
            provider_key_variable,
        )

        provider_id, kind, base_url = native_provider_choice(a)
        if not provider_id:
            refuse(
                "native_provider",
                "The native brain needs a provider (--native-provider anthropic, openrouter, "
                "or an id of your own with --native-provider-kind and --native-base-url).",
            )
        elif provider_id not in BUILTIN_PROVIDERS:
            if not is_provider_id(provider_id):
                refuse(
                    "native_provider",
                    f"{provider_id!r} is not a provider id: lowercase letters, digits and _, "
                    "starting with a letter.",
                )
            if kind not in PROVIDER_KINDS:
                refuse(
                    "native_provider_kind",
                    f"Unknown provider kind {kind!r}; use one of {', '.join(PROVIDER_KINDS)}.",
                )
            if not base_url.startswith(("http://", "https://")):
                refuse("native_base_url", "An own provider needs an http(s) base URL (--native-base-url).")
        variable = provider_key_variable(provider_id) if provider_id in BUILTIN_PROVIDERS else "the API key"
        needs = f"The native brain needs a model (--native-model) and an API key ({variable})."
        if not a.native_model:
            refuse("native_model", needs)
        if not a.native_api_key:
            refuse("native_api_key", needs)
    if refused:
        # What the next re-run would refuse to start from.
        refuse("bot_email", f"The bot's address does not fit the [email] settings this keeps: {refused[0]}.")
    if a.email_enabled:
        for name, label in (("imap_port", "IMAP"), ("smtp_port", "SMTP")):
            port = getattr(a, name)
            if not 1 <= port <= 65535:
                refuse(name, f"The {label} port must be between 1 and 65535, not {port}.")
    from .config import authserv_id_is_one_token  # noqa: PLC0415 - keep the import graph lean

    if a.email_enabled and a.authserv_id and not authserv_id_is_one_token(a.authserv_id):
        refuse(
            "authserv_id",
            "The authserv-id is the single name before the first semicolon of the "
            "Authentication-Results header, without the version number or anything "
            "after it (--authserv-id).",
        )
    # The terminal leaves [caldav] out rather than ask again; the web asks.
    if a.caldav_url and not a.uses_nextcloud and not a.caldav_password:
        refuse("caldav_password", "A calendar needs its password.")
    unknown = [p for p in a.profiles if p not in CONTAINER_PROFILES]
    if unknown:
        refuse("profiles", f"Unknown profile(s) {unknown}; known: {list(CONTAINER_PROFILES)}")
    if "signaling" in a.profiles and not (a.uses_nextcloud and a.talk_enabled):
        refuse("profiles", "The signaling profile needs Nextcloud Talk.")
    try:
        local_models.parse_speech_model(a.speech_model)
    except ValueError as exc:
        refuse("speech_model", f"The speech model (--speech-model): {exc}.")
    errors.extend(_vpn_errors(a))
    return errors


def _refuse_on(a: ContainerAnswers, *fields: str) -> None:
    """Raise the validator's first error on ``fields``, so the terminal refuses
    at the question that caused it rather than after every other one."""
    for error in validate_container_answers(a):
        if not fields or error.field in fields:
            raise SetupError(error.message)


#: Storage choices on the web setup, as `host.env`'s STORAGE names them.
STORAGE_CHOICES = ("local", "nextcloud")
#: The compose profiles the web setup offers; the rest are operator features.
WEB_SETUP_PROFILES = ("browser",)

#: Every key the web setup may send, with its JSON type: the questions it asks,
#: plus the storage choice, which no single answers field holds. Everything
#: else takes the value a `--yes` run gives it.
WEB_SETUP_FIELDS: dict[str, type] = {
    "bot_name": str,
    "user_id": str,
    "display_name": str,
    "timezone": str,
    "user_email": str,
    "hostname": str,
    "ingress": str,
    "upstream_proxy": str,
    "listen_addr": str,
    "listen_port": int,
    "tls_cert_source": str,
    "storage": str,
    "workspace": str,
    "nextcloud_url": str,
    "nextcloud_public_url": str,
    "nextcloud_username": str,
    "nextcloud_app_password": str,
    "talk_enabled": bool,
    "brain_kind": str,
    "native_base_url": str,
    "native_model": str,
    **{tier_field(tier): str for tier, _use in MODEL_TIERS},
    "native_api_key": str,
    "claude_code_oauth_token": str,
    "anthropic_listing_key": str,
    "email_enabled": bool,
    "email_provider": str,
    "imap_host": str,
    "imap_port": int,
    "imap_user": str,
    "imap_password": str,
    "smtp_host": str,
    "smtp_port": int,
    "bot_email": str,
    "authserv_id": str,
    "caldav_url": str,
    "caldav_username": str,
    "caldav_password": str,
    **{field_name: bool for field_name, _module, _question in _OPT_OUT_MODULES},
    "profiles": list,
    "speech_model": str,
    "vpn_enabled": bool,
    **{
        f"vpn_{name}": list if name in ("uses", "hosts", "direct_hosts", "countries", "cities", "relays") else str
        for name in VPN_SETTINGS
    },
    "vpn_all_sites": bool,
    **{field_name: str for field_name in VPN_KEY_FIELDS.values()},
}


def _payload_type_ok(value, expected: type) -> bool:
    if expected is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if expected is list:
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    return isinstance(value, expected)


def answers_from_payload(payload: dict, base: ContainerAnswers | None = None) -> ContainerAnswers:
    """The web setup's answers as ``ContainerAnswers``.

    Only ``WEB_SETUP_FIELDS`` are accepted, and an unknown key or a value of
    the wrong type raises ``PayloadError`` rather than being dropped. A key
    left out, or sent as ``null``, is an unasked question and takes what a
    ``--yes`` run of ``collect_container_answers`` gives it, so the two front
    ends agree on what unasked means. Validation is
    ``validate_container_answers``'s, not this function's.

    ``base`` is a re-run's prior answers (``prior_answers``). The answers
    start from a copy of it, so a key left out keeps the base value, every
    field no screen asks is kept, and a profile the stack already runs may
    stay though the web does not offer it. A key sent empty still takes the
    first-run default, and what the storage, ingress or workspace choice
    turns off is turned off whatever the base had.
    """
    if not isinstance(payload, dict):
        raise PayloadError([FieldError("", "The setup answers must be a JSON object.")])
    errors: list[FieldError] = []
    values = {}
    for key, value in payload.items():
        expected = WEB_SETUP_FIELDS.get(key)
        if expected is None:
            errors.append(FieldError("", f"Unknown setup field {key!r}."))
        elif value is None:
            continue
        elif not _payload_type_ok(value, expected):
            errors.append(FieldError(key, f"{key} must be a {expected.__name__}."))
        else:
            values[key] = value

    def text(key: str, default: str = "") -> str:
        if key in values:
            value = str(values[key]).strip()
        elif base is not None:
            value = str(getattr(base, key)).strip()
        else:
            value = ""
        return value or default

    def flag(key: str, default: bool) -> bool:
        if key in values:
            return values[key]
        return getattr(base, key) if base is not None else default

    a = dataclasses.replace(base) if base is not None else ContainerAnswers()
    a.bot_name = text("bot_name", "Istota")
    a.user_id = text("user_id")
    a.display_name = text("display_name", a.user_id)
    a.timezone = text("timezone", "")
    a.user_email = text("user_email")

    a.hostname = text("hostname", "localhost")
    default_ingress = "local" if a.hostname.split(":")[0] in ("localhost", "127.0.0.1") else "direct"
    a.ingress = text("ingress", default_ingress)
    if a.ingress == "proxied":
        a.upstream_proxy = text("upstream_proxy")
        a.listen_addr = text("listen_addr")
        if "listen_port" in values or base is None:
            a.listen_port = values.get("listen_port") or 8080
        else:
            a.listen_port = base.listen_port or 8080
        source = text("tls_cert_source")
        a.tls_cert_source = "" if source == "none" else source
    else:
        a.upstream_proxy, a.listen_addr, a.listen_port = "", "", 0
    if a.ingress == "direct":
        a.tls_cert_source = text("tls_cert_source", "acme")

    if "storage" in values:
        storage = str(values["storage"]).strip() or "local"
    elif base is not None and base.uses_nextcloud:
        storage = "nextcloud"
    else:
        storage = "local"
    if storage not in STORAGE_CHOICES:
        errors.append(FieldError("storage", f"Unknown storage {storage!r}; use local or nextcloud."))
    elif storage == "nextcloud":
        a.host_folder = False
        a.nextcloud_url = text("nextcloud_url").rstrip("/")
        if not a.nextcloud_url:
            errors.append(FieldError("nextcloud_url", "Enter your Nextcloud's address."))
        a.nextcloud_public_url = text("nextcloud_public_url", a.nextcloud_url).rstrip("/")
        a.nextcloud_username = text("nextcloud_username", "istota")
        a.nextcloud_app_password = text("nextcloud_app_password")
        a.talk_enabled = flag("talk_enabled", True)
        # The terminal's `--yes` answers: the mount, its root as the bot
        # folder, shared back; a local workspace has nothing in Nextcloud to share.
        a.workspace = text("workspace", "mount")
        if a.workspace not in WORKSPACE_CHOICES:
            errors.append(FieldError("workspace", f"Unknown workspace {a.workspace!r}; use mount or local."))
        elif a.workspace == "local":
            a.nextcloud_dav_prefix = ""
            a.nextcloud_auto_share_bot_dir = False
        elif base is None or not base.workspace_is_mount:
            a.nextcloud_auto_share_bot_dir = not a.nextcloud_dav_prefix
    else:
        a.nextcloud_url = ""

    a.brain_kind = text("brain_kind", "claude_code")
    if a.brain_kind == "native":
        # The page chooses a provider by its preset URL; a URL that is not the
        # one the base already had is a new choice, read by its host.
        url = text("native_base_url", DEFAULT_ANTHROPIC_BASE_URL)
        if base is None or url != _native_payload_url(base):
            a.native_provider = ""
            a.native_provider_kind = ""
            a.native_base_url = url
            _clear_native_models(a)
        # A blank main model is refused, not replaced: the page shows it filled in.
        for key in ("native_model", *(tier_field(tier) for tier, _use in MODEL_TIERS)):
            if key in values:
                setattr(a, key, text(key))
        if not a.native_model and "native_model" not in values:
            a.native_model = suggested_native_model(native_provider_choice(a)[0])
        a.native_api_key = text("native_api_key")
    else:
        a.claude_code_oauth_token = text("claude_code_oauth_token")
    a.anthropic_listing_key = text("anthropic_listing_key")

    a.email_enabled = flag("email_enabled", False)
    if a.email_enabled:
        # The provider first: it fills the servers in, and what was sent for
        # them goes on top.
        if "email_provider" in values:
            set_email_provider(a, values["email_provider"])
        a.imap_host = values.get("imap_host", a.imap_host).strip()
        a.imap_user = text("imap_user")
        a.smtp_host = values.get("smtp_host", a.smtp_host).strip() or a.imap_host
        a.bot_email = text("bot_email", a.imap_user)
        a.imap_password = text("imap_password")
        a.authserv_id = values.get("authserv_id", a.authserv_id).strip()
        for key in ("imap_port", "smtp_port"):
            setattr(a, key, values.get(key, getattr(a, key)))

    if not a.uses_nextcloud:
        a.caldav_url = text("caldav_url")
        if a.caldav_url:
            a.caldav_username = text("caldav_username")
            a.caldav_password = text("caldav_password")

    from .modules import module_available  # noqa: PLC0415 - keep the import graph lean

    # A module whose extra is missing is neither offered nor recorded: the
    # terminal wizard's rule in `_collect_modules`.
    for field_name, module, _question in _OPT_OUT_MODULES:
        if field_name in values and module_available(module):
            setattr(a, field_name, values[field_name])

    profiles = list(values["profiles"]) if "profiles" in values else list(a.profiles)
    kept = base.profiles if base is not None else ()
    offered = [p for p in profiles if p not in WEB_SETUP_PROFILES and p not in kept]
    if offered:
        errors.append(FieldError("profiles", f"The web setup does not offer {offered}."))
    a.profiles = tuple(profiles)

    # Sent empty it is an answer, and turns transcription off.
    if "speech_model" in values:
        a.speech_model = values["speech_model"].strip()
    elif base is None:
        a.speech_model = suggested_speech_model()

    a.vpn_enabled = flag("vpn_enabled", False)
    before = a.vpn_provider
    # The provider first: another one forgets the base's keys and address, and
    # what the page sent for the new one goes on top.
    if "vpn_provider" in values:
        set_vpn_provider(a, values["vpn_provider"])
    for field_name in (*(f"vpn_{name}" for name in VPN_SETTINGS[1:]), *VPN_KEY_FIELDS.values()):
        if field_name not in values:
            continue
        value = values[field_name]
        if isinstance(value, list):
            # An empty entry in `uses` is refused: dropped, it would leave none.
            value = tuple(
                entry.strip() for entry in value if entry.strip() or field_name == "vpn_uses")
        elif isinstance(value, str):
            value = value.strip()
        setattr(a, field_name, value)
    # Only on a change, so an unchanged re-run writes back what it read.
    if a.vpn_provider != before:
        _drop_unused_vpn_exit(a)

    if errors:
        raise PayloadError(errors, a)
    return a


def payload_from_answers(a: ContainerAnswers) -> dict:
    """The web draft that reads back as ``a``: the inverse of
    ``answers_from_payload`` over ``WEB_SETUP_FIELDS``, for a re-run's seeded
    draft. What no screen asks stays on the answers it is read against
    (``base=``). Credentials are their real values: the draft is in memory,
    and every route redacts it."""
    tls = tls_cert_source(a)
    if a.ingress == "proxied" and not tls:
        tls = "none"
    payload: dict = {
        "bot_name": a.bot_name,
        "user_id": a.user_id,
        "display_name": a.display_name or a.user_id,
        "timezone": a.timezone,
        "user_email": a.user_email,
        "hostname": a.hostname,
        "ingress": a.ingress,
        "upstream_proxy": a.upstream_proxy,
        "listen_addr": a.listen_addr,
        "listen_port": a.listen_port,
        "tls_cert_source": tls,
        "storage": "nextcloud" if a.uses_nextcloud else "local",
        "workspace": a.workspace,
        "nextcloud_url": a.nextcloud_url,
        "nextcloud_public_url": a.nextcloud_public_url,
        "nextcloud_username": a.nextcloud_username,
        "nextcloud_app_password": a.nextcloud_app_password,
        "talk_enabled": a.talk_enabled,
        "brain_kind": a.brain_kind,
        "native_base_url": _native_payload_url(a),
        "native_model": a.native_model,
        **{tier_field(tier): getattr(a, tier_field(tier)) for tier, _use in MODEL_TIERS},
        "native_api_key": a.native_api_key,
        "claude_code_oauth_token": a.claude_code_oauth_token,
        "anthropic_listing_key": a.anthropic_listing_key,
        "email_enabled": a.email_enabled,
        "email_provider": a.email_provider,
        "imap_host": a.imap_host,
        "imap_port": a.imap_port,
        "imap_user": a.imap_user,
        "imap_password": a.imap_password,
        "smtp_host": a.smtp_host,
        "smtp_port": a.smtp_port,
        "bot_email": a.bot_email,
        "authserv_id": a.authserv_id,
        "caldav_url": a.caldav_url,
        "caldav_username": a.caldav_username,
        "caldav_password": a.caldav_password,
        **{field_name: getattr(a, field_name) for field_name, _module, _question in _OPT_OUT_MODULES},
        "profiles": list(a.profiles),
        "speech_model": a.speech_model,
        "vpn_enabled": a.vpn_enabled,
        **{field_name: getattr(a, field_name) for field_name in VPN_KEY_FIELDS.values()},
    }
    for name in VPN_SETTINGS:
        value = getattr(a, f"vpn_{name}")
        payload[f"vpn_{name}"] = list(value) if isinstance(value, tuple) else value
    assert payload.keys() == WEB_SETUP_FIELDS.keys()
    return payload


def _follow(prior_value: str, prior_source: str, new_source: str) -> str:
    """A default that tracks another answer: the new source when the prior
    value was empty or was the prior source, else the prior value."""
    return new_source if prior_value in ("", prior_source) else prior_value


def _price_text(value: float) -> str:
    """Dollars, with the third decimal a cheap model needs: `$2.00`, `$0.019`."""
    text = f"{value:.3f}"
    return "$" + (text[:-1] if text.endswith("0") else text)


def _collect_native_models(a, provider_id, text, flag, *, input_fn, out, interactive) -> None:  # noqa: ANN001
    """The models step on the terminal: the main model, then the tiers.

    Enter takes the suggested model for everything. `--yes` asks no provider
    for its list.
    """
    from istota.brain._aliases import split_effort  # noqa: PLC0415

    prices: dict[str, dict] = {}
    if interactive:
        listed = asyncio.run(listed_models(provider_id, timeout=MODEL_LIST_SECONDS))
        prices = {model["id"]: model for model in listed}

    def say_price(model: str) -> None:
        price = prices.get(model)
        if price and price["input_price"] is not None:
            out(f"  {model}: listed at {_price_text(price['input_price'])} in and "
                f"{_price_text(price['output_price'])} out per million tokens.")

    a.native_model = text("native_model", "Main model", a.native_model or suggested_native_model(provider_id))
    say_price(a.native_model)

    given = {tier: flag(tier_field(tier)) for tier, _use in MODEL_TIERS}
    for tier, model in given.items():
        if model is not None:
            setattr(a, tier_field(tier), model.strip())
    if not interactive or not a.native_model or any(model is not None for model in given.values()):
        return
    current = native_tier_models(a)
    if _ask_yes_no(input_fn, "Use this one model for everything?", not current, out=out):
        for tier, _use in MODEL_TIERS:
            setattr(a, tier_field(tier), "")
        return
    for tier, use in MODEL_TIERS:
        out(f"  {tier}: {use}.")
        model = _ask(input_fn, f"Model for {tier}", current.get(tier) or a.native_model).strip()
        setattr(a, tier_field(tier), "" if model == a.native_model else model)
        # Only a tier's model can carry an effort; the main one is sent as written.
        say_price(split_effort(model)[0])


def _speech_size(model: local_models.LocalModel) -> str:
    return f"{model.size / 1e9:.1f} GB to download, {model.memory_gb:g} GB of memory while it runs"


def speech_explanation() -> tuple[str, ...]:
    names = list(local_models.COHERE_LANGUAGES.values())
    large, small = local_models.SPEECH_MODELS.values()
    return (
        "  Voice messages and recordings become text on this server, with a speech",
        "  model that is downloaded in the background after Istota first starts.",
        f"    {large.name}: {_speech_size(large)}",
        f"    {small.name}: {_speech_size(small)},",
        "      and it makes more mistakes",
        "    off: no transcription, and nothing to download",
        "    or a GGUF file on Hugging Face, as <owner>/<repository>/<file>.gguf",
        *textwrap.wrap(
            f"The first two know {', '.join(names[:-1])} and {names[-1]}. Speech in another language is "
            "usually refused by name, and sometimes comes back as wrong text.",
            width=74, initial_indent="  ", subsequent_indent="  ",
        ),
    )


def _speech_answer(typed: str) -> str:
    typed = typed.strip()
    return "" if typed.lower() == "off" else typed


def _collect_speech_model(a: ContainerAnswers, flag, *, input_fn, out, interactive, first_run) -> None:  # noqa: ANN001
    if first_run:
        a.speech_model = suggested_speech_model()
    given = flag("speech_model")
    if given is None and interactive:
        for line in speech_explanation():
            out(line)
        for _ in range(3):
            given = _ask(input_fn, "Speech model", a.speech_model or "off")
            try:
                local_models.parse_speech_model(_speech_answer(given))
                break
            except ValueError as exc:
                out(f"  {exc}.")
    if given is not None:
        a.speech_model = _speech_answer(given)
        _refuse_on(a, "speech_model")
    elif first_run:
        chosen = local_models.SPEECH_MODELS[a.speech_model]
        out(f"  Speech model: {chosen.name}, {_speech_size(chosen)}. It is downloaded after Istota")
        out("  first starts. Change it with --speech-model, or off.")


VPN_INTRO = (
    "  Some websites refuse servers, or visitors from other countries. The bot can",
    "  read those through a VPN you have an account with. Most installs do not",
    "  need one, and it can be set up later under Admin > Configuration.",
)
VPN_EXPLANATION = (
    "  You need a WireGuard configuration, made on the provider's website for this",
    "  server alone: a key that is used in two places stops working in one of them.",
    "  It is a small text file. Open it in a text editor; the next answers are lines",
    "  of it. It holds a private key, so do not share it. Choose custom for any other",
    "  WireGuard server, your own included.",
)


def _vpn_entries(raw: list[str] | str) -> tuple[str, ...]:
    """A list answer, from commas or a repeated flag. `any` and `none` are no entry."""
    text = raw if isinstance(raw, str) else ",".join(raw)
    entries = (entry.strip() for entry in text.split(","))
    return tuple(entry for entry in entries if entry and entry.lower() not in ("any", "none"))


def _vpn_uses(raw: list[str] | str) -> tuple[str, ...]:
    """The parts in an answer. Only the word `none` is no part: anything else
    that names none is kept for the validator to refuse."""
    text = raw if isinstance(raw, str) else ",".join(raw)
    words = tuple(word.strip().lower() for word in text.split(",") if word.strip())
    if words == ("all",):
        return _vpn_parts()
    return () if words == ("none",) else words or ("",)


def _set_vpn_hosts(a: ContainerAnswers, hosts: tuple[str, ...]) -> None:
    """Take the websites answer. `all` is every website, and keeps the list."""
    a.vpn_all_sites = any(host.lower() == "all" for host in hosts)
    if not a.vpn_all_sites:
        a.vpn_hosts = hosts


def _set_vpn_exit(a: ContainerAnswers, *, countries=None, cities=None, relays=None) -> None:  # noqa: ANN001
    """Take the exit settings that were given. Relays win over the other two, and
    a city belongs to a country, so a new country or city drops what would
    still hold the exit where it was."""
    if countries is not None or cities is not None:
        a.vpn_relays = ()
    if countries is not None:
        if countries != a.vpn_countries:
            a.vpn_cities = ()
        a.vpn_countries = countries
    if cities is not None:
        a.vpn_cities = cities
    if relays is not None:
        a.vpn_relays = relays


def _collect_vpn(a, flag, secret, *, input_fn, out, interactive) -> None:  # noqa: ANN001
    """The VPN step on the terminal. Off leaves the other settings and the keys."""
    from .config import VPN_PROVIDERS, VpnConfig  # noqa: PLC0415 - keep the import graph lean

    provider = flag("vpn_provider")
    texts = {name: flag(f"vpn_{name}") for name in ("address", "endpoint", "public_key", "when_down")}
    lists = {
        name: None if given is None else _vpn_entries(given)
        for name, given in (
            ("hosts", flag("vpn_host")), ("direct_hosts", flag("vpn_direct_host")), ("countries", flag("vpn_country")),
            ("cities", flag("vpn_city")), ("relays", flag("vpn_relay")),
        )
    }
    uses = flag("vpn_use")
    given = any(value is not None for value in (provider, uses, *texts.values(), *lists.values()))
    if flag("no_vpn", False):
        if given:
            raise SetupError("--no-vpn turns the VPN off, so it takes no other --vpn option.")
        a.vpn_enabled = False
        return
    if provider:
        a.vpn_enabled = True
    elif interactive:
        for line in VPN_INTRO:
            out(line)
        a.vpn_enabled = _ask_yes_no(input_fn, "Read websites through a VPN?", a.vpn_enabled, out=out)
        if not a.vpn_enabled:
            return
    if interactive:
        for line in VPN_EXPLANATION:
            out(line)
        if not provider:
            provider = _ask_choice(input_fn, "VPN provider", VPN_PROVIDERS, a.vpn_provider, out=out)
        if not provider:
            out("  No provider; the VPN stays off.")
            a.vpn_enabled = False
            return
    if provider:
        set_vpn_provider(a, provider)
        _refuse_on(a, "vpn_provider")
    elif given and not a.vpn_provider:
        raise SetupError("The --vpn options need a provider (--vpn-provider).")
    if not a.vpn_provider:
        return

    def ask(name: str, prompt: str, *, blank: str = "") -> None:
        """One setting, asked again while the validator refuses it."""
        field_name = f"vpn_{name}"
        for attempt in range(3):
            current = getattr(a, field_name)
            is_list = isinstance(current, tuple)
            default = (", ".join(current) if is_list else current) or blank
            if name == "hosts" and a.vpn_all_sites:
                default = "all"
            elif name == "uses" and set(current) in (set(), set(_vpn_parts())):
                default = "all" if current else "none"
            raw = _ask(input_fn, prompt, default)
            if raw != default:
                if name in ("countries", "cities"):
                    _set_vpn_exit(a, **{name: _vpn_entries(raw)})
                elif name == "hosts":
                    _set_vpn_hosts(a, _vpn_entries(raw))
                elif name == "uses":
                    a.vpn_uses = _vpn_uses(raw)
                else:
                    setattr(a, field_name, _vpn_entries(raw) if is_list else raw)
            refusal = next((e.message for e in _vpn_errors(a) if e.field == field_name), "")
            if not refusal:
                return
            if attempt < 2:
                out(f"  {refusal}.")
        raise SetupError(refusal)

    for name, value in texts.items():
        if value is not None:
            setattr(a, f"vpn_{name}", value.strip())
    if uses is not None:
        a.vpn_uses = _vpn_uses(uses)
    if lists["hosts"] is not None:
        _set_vpn_hosts(a, lists["hosts"])
    if lists["direct_hosts"] is not None:
        a.vpn_direct_hosts = lists["direct_hosts"]
    _set_vpn_exit(a, countries=lists["countries"], cities=lists["cities"], relays=lists["relays"])

    custom = a.vpn_provider == "custom"
    if interactive:
        if texts["address"] is None:
            ask("address", "The IPv4 address on its Address line, such as 10.64.0.2/32")
        if custom:
            if texts["endpoint"] is None:
                ask("endpoint", "The server, on its Endpoint line, as an IPv4 address and port")
            if texts["public_key"] is None:
                ask("public_key", "The server's public key, on its PublicKey line")
        if uses is None:
            out("  What uses it: the browser, web_fetch (page reads without the browser) and feeds.")
            out("  What you leave out reads directly, with this server's own address.")
            ask("uses", f"What uses the VPN: {', '.join(_vpn_parts())}, separated by commas, or all or none")
        if lists["hosts"] is None:
            out("  Which websites? Each covers its subdomains: example.com covers www.example.com.")
            ask("hosts", "Websites to read through the VPN, separated by commas, or all")
        if a.vpn_all_sites and lists["direct_hosts"] is None:
            ask("direct_hosts", "Websites to read directly anyway, or none", blank="none")
        if texts["when_down"] is None:
            out("  If the VPN stays down, its websites can be read directly, with this server's own")
            out("  address (direct, fail open), or not at all (block, fail closed). Istota tries the")
            out("  VPN again by itself either way.")
            ask("when_down", "What to do while the VPN stays down: direct or block")
        if not custom and all(lists[name] is None for name in ("countries", "cities", "relays")):
            if a.vpn_relays:
                out(f"  It leaves from {', '.join(a.vpn_relays)} now. Enter keeps that, and another answer replaces it.")
            if a.vpn_provider == "windscribe":
                ask("cities", "City it leaves from, or any", blank="any")
            else:
                ask("countries", "Country it leaves from, by its English name, or any", blank="any")
    if interactive:
        out("  The keys are not shown while you type or paste them.")
    stored = a.vpn_private_key
    a.vpn_private_key = secret(
        "istota_vpn_wireguard_private_key", "The key on its PrivateKey line", stored,
    )
    if stored and a.vpn_private_key != stored:
        # It came with the other key, and a stale one stops the tunnel.
        a.vpn_preshared_key = ""
    a.vpn_preshared_key = secret(
        "istota_vpn_wireguard_preshared_key", "The key on its PresharedKey line, if it has one",
        a.vpn_preshared_key,
    )
    if not a.vpn_enabled:
        return
    if interactive:
        missing = [e for e in _vpn_errors(a) if e.field in VPN_KEY_FIELDS.values()]
        if missing:
            out(f"  {missing[0].message} The VPN stays off, and its settings are kept.")
            a.vpn_enabled = False
            return
    _refuse_on(a, *(f"vpn_{name}" for name in VPN_SETTINGS), *VPN_KEY_FIELDS.values())
    if not a.vpn_uses:
        out("  Nothing uses the VPN, so every website is read directly.")
    elif not VpnConfig(**vpn_table(a)).in_use():
        out("  No website is listed, so nothing uses the VPN until you add one.")
    if not custom and not (a.vpn_countries or a.vpn_cities or a.vpn_relays):
        out("  With no country chosen, the VPN can leave from any country.")


def mail_provider_lines(provider: MailProvider) -> tuple[str, ...]:
    """What the terminal says about a mail provider: its caveats, and what has
    to be done there before Istota can use the mailbox."""
    documented = {"yes": "yes", "no": "no", "unknown": "not documented"}
    lines = [
        "",
        f"  {provider.name}",
        f"    A catch-all for the domain: {documented[provider.catch_all]}",
        f"    A subdomain as the mail domain: {documented[provider.subdomain]}",
        f"    Sending as any address at the domain: {documented[provider.send_as]}",
        *(f"    {line}" for caveat in provider.caveats for line in textwrap.wrap(caveat, 74)),
    ]
    if provider.own_domain:
        lines += ["", "  An account there is not enough: it has to be set up for Istota's domain first."]
    if provider.website:
        lines.append(f"  Plans and prices: {provider.website}")
    groups = (
        ("", [step for step in provider.steps if not step.catchall_only]),
        ("  Only for catch-all mode, which makes every address at the domain Istota's:",
         [step for step in provider.steps if step.catchall_only]),
    )
    number = 0
    for heading, steps in groups:
        if heading and steps:
            lines.append(heading)
        for step in steps:
            number += 1
            lines += textwrap.wrap(step.text, 76, initial_indent=f"  {number}. ", subsequent_indent="     ")
            if step.link:
                lines.append(f"     {step.link}")
    if any(step.catchall_only for step in provider.steps):
        lines += [
            "  Setup leaves catch-all mode off. Turn it on under Admin > Configuration once",
            "  `istota email probe` has seen a message arrive through the rule. The probe also",
            "  answers what the provider does not document.",
        ]
    return tuple(lines)


def _collect_email_provider(a, flag, *, input_fn, out, interactive) -> None:  # noqa: ANN001
    from .mail.providers import CLI_IDS, OTHER, PROVIDERS, get_provider  # noqa: PLC0415 - keep the import graph lean

    chosen = flag("email_provider")
    if chosen is None and interactive:
        ids = CLI_IDS
        out("  Istota needs a mailbox it can reach over IMAP and SMTP with a password. Who hosts it?")
        for provider, provider_id in zip(PROVIDERS, ids):
            out(f"    {provider_id:<17} {provider.name}")
        current = a.email_provider or OTHER
        if current not in ids:
            # Written by a later release: Enter keeps it.
            ids = (*ids, current)
        chosen = _ask_choice(input_fn, "Mail provider", ids, current, out=out)
    if chosen is not None:
        set_email_provider(a, "" if chosen == OTHER else chosen)
    if interactive:
        provider = get_provider(a.email_provider)
        for line in mail_provider_lines(provider) if provider else ():
            out(line)


def _offered_address(a, *, input_fn, out) -> str:  # noqa: ANN001
    """The address to put in the question for the bot's own, after saying why it is offered."""
    from .mail import domain_dns  # noqa: PLC0415 - keep the import graph lean

    name, tunnel = mail_site(a)
    got = domain_dns.suggest_address(
        bot_email=a.bot_email or a.imap_user, bot_name=a.bot_name, site_name=name, tunnel=tunnel,
        provider_id=a.email_provider,
    )
    state, domain, address = got["state"], got["domain"], got["address"]
    if state == "none":
        return ""
    out("")
    if state == "failed":
        out(f"  Could not check whether {domain} already has mail, so no address is suggested.")
        return ""
    if state == "elsewhere":
        out(f"  {domain} already has its mail at another server ({', '.join(got['mx'])}), so it is not")
        out("  suggested as the bot's mail domain.")
        return ""
    if state == "ask":
        out(f"  {domain} already has a mail server: {', '.join(got['mx'])}.")
        return address if _ask_yes_no(input_fn, "Is that the server the bot will use?", False, out=out) else ""
    out(f"  Suggested address for the bot: {address}")
    if got["reason"] in ("tunnel", "cname"):
        out(f"  DNS allows no MX record at {domain.removeprefix('mail.')} itself, so this one has mail. in front.")
    elif got["reason"] == "no_mail":
        out(f"  DNS says {domain} takes no mail; its MX record has to be replaced.")
    elif got["reason"] == "own_name":
        out(f"  Use it only if nobody else has mail at {domain}: its MX record will point at your provider.")
        out(f"  If your DNS provider refuses an MX for {domain}, use mail.{domain} in its place.")
    return address


def address_domain_lines(a: ContainerAnswers) -> tuple[str, ...]:
    """A warning when DNS says the bot's domain cannot take its mail as answered."""
    from .mail import domain_dns  # noqa: PLC0415 - keep the import graph lean

    got = domain_dns.check_address_domain(a.bot_email or a.imap_user, a.email_provider)
    domain = got["domain"]
    if got["state"] == "elsewhere":
        return (
            f"  Warning: the MX of {domain} is {', '.join(got['mx'])}, which is not this provider's.",
            "  Mail to the bot goes there until DNS is changed.",
        )
    if got["state"] == "cname":
        return (f"  Warning: {domain} is a CNAME, and DNS allows no MX beside one.",)
    if got["state"] in ("none", "no_mail"):
        return (f"  {domain} has no MX record yet, so no mail reaches the bot until you add one.",)
    if got["state"] == "failed":
        return (f"  Could not check where mail for {domain} goes.",)
    return ()


def collect_container_answers(
    args, *, input_fn, out, getpass_fn, current_storage: str = "",
    prior: ContainerAnswers | None = None, forwarded_port: int = 0, on_desktop_app: bool = False,
) -> ContainerAnswers:
    """Build ``ContainerAnswers`` from flags and (unless ``--yes``) prompts.

    Non-interactively, credentials come from the environment under the names
    the daemon reads them by (``ISTOTA_NEXTCLOUD_APP_PASSWORD``,
    ``ANTHROPIC_API_KEY``, ...), never from argv. Every refusal is
    ``validate_container_answers``'s, raised at the question it is about.

    ``prior`` is what the stack's files say on a re-run (``prior_answers``).
    The answers start from a copy of it, so every prompt default and every
    ``--yes`` fallback is the current value, a question never asked keeps it,
    and an empty credential answer keeps the stored one. Flags still win. The
    user and their per-user settings are kept and shown, not asked: those live
    in the profile row, which a config edit does not change.

    ``current_storage`` is host.env's STORAGE before this run, the fallback
    when there is no prior. A host folder is kept when ``--storage`` is not
    given, so a re-run does not move the workspace off the user's folder; it is
    asked for by no question, since only the local VM's ``create`` sets one up.

    ``forwarded_port`` is host.env's LOCAL_FORWARD_PORT (``forwarded_port()``):
    with no prior it is the hostname's default, and a ``local`` hostname on
    another port is refused.

    ``on_desktop_app`` is host.env's ISTOTA_DESKTOP_APP (``desktop_app()``).
    """
    interactive = not getattr(args, "yes", False)
    a = dataclasses.replace(prior) if prior is not None else ContainerAnswers()
    a.forwarded_port = forwarded_port
    a.desktop_app = on_desktop_app
    if prior is None and forwarded_port:
        a.hostname = local_address(forwarded_port)

    def flag(name: str, default=None):
        value = getattr(args, name, None)
        return default if value is None else value

    def text(name: str, prompt: str, default: str) -> str:
        value = flag(name)
        if value is None and interactive:
            value = _ask(input_fn, prompt, default)
        return (value if value is not None else default).strip()

    def secret(name: str, label: str, current: str) -> str:
        value = _env_credential(name)
        if not value and interactive:
            value = _ask_secret_optional(getpass_fn, label, keeps=bool(current))
        return value or current

    a.bot_name = text("bot_name", "Bot name", a.bot_name) or "Istota"

    kept_user = bool(a.user_id) and flag("user") in (None, a.user_id)
    if kept_user:
        out(f"  First admin: {a.user_id} ({a.display_name}, {a.timezone or 'no timezone set'}"
            f"{', ' + a.user_email if a.user_email else ''}).")
        out("  Their name, timezone, email and modules are changed in Settings, not here.")
        a.display_name = flag("display_name", a.display_name)
        a.timezone = flag("timezone", a.timezone)
        a.user_email = flag("user_email", a.user_email)
    else:
        a.user_id = text("user", "First admin's user id (their login name)", "")
        _refuse_on(a, "user_id")
        a.display_name = text("display_name", "Display name", a.user_id) or a.user_id
        tz = text("timezone", "Timezone (IANA, e.g. Europe/Berlin; Enter to leave unset)", "")
        if tz and not is_valid_timezone(tz):
            out(f"  '{tz}' is not a valid IANA timezone; using UTC.")
            tz = "UTC"
        a.timezone = tz
        a.user_email = text("user_email", "Their email address (optional)", "")

    # Ingress and the public name.
    a.hostname = text("hostname", "Public hostname (as browsers reach it)", a.hostname)
    if prior is not None and a.hostname == prior.hostname:
        default_ingress = prior.ingress
    else:
        default_ingress = "local" if a.hostname.split(":")[0] in ("localhost", "127.0.0.1") else "direct"
    ingress = flag("ingress")
    if ingress is None and interactive:
        out("  Ingress: direct (this VM terminates TLS), proxied (behind your own")
        out("  reverse proxy on a private network), local (loopback, a laptop VM).")
        ingress = _ask_choice(input_fn, "Ingress", tuple(INGRESS_HOPS), default_ingress, out=out)
    a.ingress = ingress or default_ingress
    _refuse_on(a, "ingress", "hostname")
    if ended_public_address(a):
        out(f"  {ended_public_address(a)}")
    was_proxied = prior is not None and prior.ingress == "proxied"
    if a.ingress == "proxied":
        a.upstream_proxy = text(
            "upstream_proxy", "Upstream proxy address(es) or CIDR(s), comma-separated",
            a.upstream_proxy,
        )
        _refuse_on(a, "upstream_proxy")
        a.listen_addr = text(
            "listen_addr", "Address to listen on (the VM's private interface)", a.listen_addr,
        )
        _refuse_on(a, "listen_addr")
        port_default = a.listen_port or 8080
        a.listen_port = int(flag("listen_port") or (
            _ask_port(input_fn, "Port to listen on", port_default, out=out) if interactive else port_default
        ))
        _refuse_on(a, "listen_port")
        if interactive:
            out("  The hop from the proxy to this VM: self-signed encrypts it with a")
            out("  certificate made here, which you pin in the proxy (provision.sh prints")
            out("  how); files uses one you provide; none is plain HTTP, acceptable only")
            out("  on a network nothing else shares.")
        # No ACME here: the public name points at the upstream, not this VM.
        kept_source = a.tls_cert_source if was_proxied else ""
        source = flag("tls_cert_source")
        if source is None and interactive:
            source = _ask_choice(
                input_fn, "TLS on the hop from the proxy", ("self-signed", "files", "none"),
                (kept_source or "none") if was_proxied else "self-signed", out=out,
            )
        if source is None:
            source = kept_source
        if source == "none":
            source = ""
        a.tls_cert_source = source or ""
        _refuse_on(a, "tls_cert_source")
    if a.ingress == "direct":
        kept_source = a.tls_cert_source if a.tls_cert_source in ("acme", "files") else "acme"
        a.tls_cert_source = _ask_choice(
            input_fn, "Certificates from", ("acme", "files"), kept_source, out=out,
        ) if flag("tls_cert_source") is None and interactive else (flag("tls_cert_source") or kept_source)
        _refuse_on(a, "tls_cert_source")

    # Where the workspace is: a folder the host shares in, a Nextcloud, or the
    # state volume.
    storage = flag("storage")
    if storage is None:
        if prior is not None:
            storage = "host-folder" if prior.host_folder else None
        elif current_storage == "host-folder":
            storage = "host-folder"
    if storage not in (None, "local", "host-folder"):
        raise SetupError(f"Unknown storage {storage!r}; use local or host-folder.")
    a.host_folder = storage == "host-folder"
    if a.host_folder and flag("nextcloud_url"):
        raise SetupError(
            "--storage host-folder is a folder the host shares in as the workspace; "
            "it cannot be combined with a Nextcloud (--nextcloud-url)."
        )

    # Nextcloud, or none; with it, the workspace on the mount or local.
    prior_nc_url = a.nextcloud_url
    nc_url = flag("nextcloud_url")
    if nc_url is None and a.host_folder:
        nc_url = ""
    if nc_url is None and interactive:
        use_nc = _ask_yes_no(
            input_fn, "Connect to an existing Nextcloud (files and Talk)?", bool(prior_nc_url), out=out,
        )
        nc_url = _ask(input_fn, "Nextcloud URL as this stack reaches it", prior_nc_url) if use_nc else ""
    if nc_url is None:
        nc_url = prior_nc_url
    a.nextcloud_url = (nc_url or "").strip().rstrip("/")
    if a.uses_nextcloud:
        a.nextcloud_public_url = text(
            "nextcloud_public_url", "Nextcloud URL as browsers reach it",
            _follow(a.nextcloud_public_url, prior_nc_url, a.nextcloud_url),
        ).rstrip("/")
        a.nextcloud_username = text("nextcloud_user", "The bot's Nextcloud user", a.nextcloud_username)
        a.nextcloud_app_password = secret(
            "istota_nextcloud_app_password", "Its app password", a.nextcloud_app_password,
        )
        workspace = flag("workspace")
        if workspace is None and interactive:
            out("  Where should the workspace live? mount uses the bot account's files in")
            out("  Nextcloud through an rclone mount on the VM. local keeps files on this VM")
            out("  and shows them in the web UI.")
            workspace = _ask_choice(input_fn, "Workspace", WORKSPACE_CHOICES, a.workspace, out=out)
        a.workspace = workspace or a.workspace
        if a.workspace not in WORKSPACE_CHOICES:
            raise SetupError(f"Unknown workspace {a.workspace!r}; use mount or local.")
        if a.workspace == "local":
            # Nothing of the workspace is in Nextcloud, so there is no folder
            # to name and nothing to share back.
            a.nextcloud_dav_prefix = ""
            a.nextcloud_auto_share_bot_dir = False
        else:
            a.nextcloud_dav_prefix = text(
                "nextcloud_dav_prefix",
                "Folder in the bot's files that holds the workspace (blank for the root)",
                a.nextcloud_dav_prefix,
            )
            if prior is not None and prior.workspace_is_mount:
                share_default = prior.nextcloud_auto_share_bot_dir
            else:
                share_default = not a.nextcloud_dav_prefix
            if flag("no_nextcloud_auto_share", False):
                a.nextcloud_auto_share_bot_dir = False
            elif interactive:
                a.nextcloud_auto_share_bot_dir = _ask_yes_no(
                    input_fn, "Share each user's bot folder back to them over OCS?",
                    share_default, out=out,
                )
            else:
                a.nextcloud_auto_share_bot_dir = share_default
        if flag("no_talk", False):
            a.talk_enabled = False
        elif interactive:
            a.talk_enabled = _ask_yes_no(input_fn, "Use Nextcloud Talk?", a.talk_enabled, out=out)
        a.oauth_client_id = text(
            "oauth_client_id", "OAuth2 client id for Nextcloud login (blank to skip)", a.oauth_client_id,
        )
        if a.oauth_client_id:
            a.oauth_client_secret = secret(
                "istota_web_oauth2_client_secret", "OAuth2 client secret", a.oauth_client_secret,
            )
            if not a.oauth_client_secret:
                out("  No client secret; Nextcloud login stays off.")
                a.oauth_client_id = ""
    elif flag("workspace") not in (None, "local"):
        raise SetupError("A mount workspace needs Nextcloud (--nextcloud-url).")
    if flag("no_email_login", False):
        a.email_login = False

    # Brain.
    kind = flag("brain")
    if kind is None and interactive:
        kind = _ask_choice(input_fn, "Model backend", ("claude_code", "native"), a.brain_kind, out=out)
    a.brain_kind = kind or a.brain_kind
    if a.brain_kind == "native":
        from istota.llm.providers import BUILTIN_PROVIDERS, provider_key_variable  # noqa: PLC0415

        provider = flag("native_provider")
        if provider is None and interactive:
            current, _kind, _url = native_provider_choice(a)
            choice = current if current in BUILTIN_PROVIDERS else ("own" if current else "anthropic")
            out("  Provider: anthropic or openrouter, or own for an endpoint of your own")
            out("  (a local server, a gateway).")
            choice = _ask_choice(input_fn, "Model provider", ("anthropic", "openrouter", "own"), choice, out=out)
            provider = choice if choice != "own" else text(
                "native_provider_id", "Provider id (lowercase letters, digits and _)",
                current if current and current not in BUILTIN_PROVIDERS else "local",
            )
        if provider is not None:
            if provider != a.native_provider:
                a.native_api_key = ""
                _clear_native_models(a)
            a.native_provider = provider.strip()
        if a.native_provider and a.native_provider not in BUILTIN_PROVIDERS:
            a.native_provider_kind = text(
                "native_provider_kind", "Provider kind (openai_compat, anthropic, openrouter)",
                a.native_provider_kind or "openai_compat",
            )
            a.native_base_url = text("native_base_url", "API base URL", a.native_base_url)
        elif not a.native_provider:
            # `--native-base-url` alone names a provider by its host, as a
            # pre-provider config did.
            a.native_base_url = (flag("native_base_url") or a.native_base_url).strip()
        _refuse_on(a, "native_provider", "native_provider_kind", "native_base_url")
        provider_id, _kind, _url = native_provider_choice(a)
        key_name = provider_key_variable(provider_id).lower() if provider_id else "istota_brain_native_api_key"
        # The provider's own variable first, then the legacy one a pre-provider
        # environment holds (`config.LEGACY_PROVIDER_SOURCES`).
        key = _env_credential(key_name) or _env_credential("istota_brain_native_api_key")
        if not key and interactive:
            key = _ask_secret_optional(getpass_fn, "API key", keeps=bool(a.native_api_key))
        a.native_api_key = key or a.native_api_key
        _collect_native_models(a, provider_id, text, flag, input_fn=input_fn, out=out, interactive=interactive)
        _refuse_on(a, "brain_kind", "native_model", "native_api_key")
    else:
        a.claude_code_oauth_token = secret(
            "claude_code_oauth_token", "Claude Code OAuth token", a.claude_code_oauth_token,
        )
        if not a.claude_code_oauth_token:
            # The provider's variable, then the legacy one a pre-provider
            # environment holds (`config.LEGACY_PROVIDER_SOURCES`).
            key = _env_credential("istota_provider_anthropic_api_key") or _env_credential("anthropic_api_key")
            if not key and interactive:
                key = _ask_secret_optional(getpass_fn, "Anthropic API key", keeps=bool(a.anthropic_api_key))
            a.anthropic_api_key = key or a.anthropic_api_key
        if not (a.claude_code_oauth_token or a.anthropic_api_key):
            out("  No Claude credential given; add one to secrets/ before the first task.")
    # The model-listing key, on either path. Never from the environment: a
    # `--yes` run reads it from a file it is pointed at.
    listing_file = flag("anthropic_model_listing_key_file")
    if listing_file:
        try:
            a.anthropic_listing_key = Path(listing_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SetupError(
                f"--anthropic-model-listing-key-file: cannot read {listing_file} ({type(exc).__name__})"
            ) from None
    elif interactive:
        out("  Optional: a key used only to list Anthropic's models (create it in a")
        out("  Console workspace with a spend limit of zero); leave empty to use the")
        out("  list istota ships.")
        key = _ask_secret_optional(getpass_fn, "Model-listing key", keeps=bool(a.anthropic_listing_key))
        a.anthropic_listing_key = key or a.anthropic_listing_key

    # Email.
    if flag("email", False):
        a.email_enabled = True
    elif interactive:
        a.email_enabled = _ask_yes_no(input_fn, "Enable email (IMAP/SMTP)?", a.email_enabled, out=out)
    if a.email_enabled:
        _collect_email_provider(a, flag, input_fn=input_fn, out=out, interactive=interactive)
        offered = _offered_address(a, input_fn=input_fn, out=out) if interactive and flag("bot_email") is None else ""
        prior_imap_host, prior_imap_user = a.imap_host, a.imap_user

        def port(name: str, prompt: str) -> int:
            value = flag(name)
            if value is None and interactive:
                value = _ask_port(input_fn, prompt, getattr(a, name), out=out)
            return value if value is not None else getattr(a, name)

        a.imap_host = text("imap_host", "IMAP host", a.imap_host)
        a.imap_port = port("imap_port", "IMAP port")
        a.imap_user = text("imap_user", "IMAP user", a.imap_user or offered)
        a.smtp_host = text("smtp_host", "SMTP host", _follow(a.smtp_host, prior_imap_host, a.imap_host))
        a.smtp_port = port("smtp_port", "SMTP port")
        address = _follow(a.bot_email, prior_imap_user, a.imap_user)
        a.bot_email = text(
            "bot_email", "The bot's email address", address if "@" in address or not offered else offered,
        )
        _refuse_on(a, "imap_port", "smtp_port", "bot_email")
        if interactive:
            for line in address_domain_lines(a):
                out(line)
        if ends_catchall(a):
            out("  Catch-all mode is turned off, since it was set for the old mail domain. Turn it on")
            out("  again under Admin > Configuration once the new one delivers every address here.")
        if shows_bot_address(a):
            out("  Mail sent as an alias still has the bot's own address in the raw message, because")
            out("  [email] send_as is \"header\".")
        a.imap_password = secret("istota_email_imap_password", "IMAP password", a.imap_password)
        if interactive and flag("authserv_id") is None:
            for line in AUTHSERV_ID_EXPLANATION:
                out(line)
        a.authserv_id = text("authserv_id", "Mail server's authserv-id (Enter to skip)", a.authserv_id)
        _refuse_on(a, "authserv_id")
        for line in sender_match_lines(a):
            out(line)
    elif ends_catchall(a):
        out("  Catch-all mode is turned off too, since email is off.")

    # Calendar, where there is no Nextcloud to derive it from.
    if not a.uses_nextcloud:
        caldav = flag("caldav_url")
        if caldav is None and interactive:
            if _ask_yes_no(input_fn, "Point calendar at a CalDAV server?", bool(a.caldav_url), out=out):
                caldav = _ask(input_fn, "CalDAV URL", a.caldav_url)
            else:
                caldav = ""
        if caldav is None:
            caldav = a.caldav_url
        a.caldav_url = (caldav or "").strip()
        if a.caldav_url:
            a.caldav_username = text("caldav_username", "CalDAV username", a.caldav_username)
            a.caldav_password = secret("istota_caldav_password", "CalDAV password", a.caldav_password)
            if not a.caldav_password:
                out("  No CalDAV password; leaving [caldav] out.")
                a.caldav_url = a.caldav_username = ""

    # Modules.
    if flag("location", False):
        a.location_enabled = True
    elif interactive:
        a.location_enabled = _ask_yes_no(
            input_fn, "Enable GPS/location tracking?", a.location_enabled, out=out,
        )
    _collect_modules(a, args, interactive=interactive and not kept_user, input_fn=input_fn, out=out)
    if flag("developer", False):
        a.developer_enabled = True
    elif interactive:
        a.developer_enabled = _ask_yes_no(
            input_fn, "Enable the developer skill?", a.developer_enabled, out=out,
        )
    if a.developer_enabled:
        # Not asked: each user connects their own. One supplied anyway is copied
        # to the admins at the first start.
        a.gitlab_token = _env_credential("istota_developer_gitlab_token") or a.gitlab_token
        a.github_token = _env_credential("istota_developer_github_token") or a.github_token

    _collect_speech_model(
        a, flag, input_fn=input_fn, out=out, interactive=interactive, first_run=prior is None,
    )

    # Compose profiles.
    profiles = list(flag("profile", []) or [])
    if not profiles and interactive:
        kept = set(a.profiles)
        if _ask_yes_no(
            input_fn, "Run the browser container?",
            "browser" in kept if prior is not None else True, out=out,
        ):
            profiles.append("browser")
        if a.uses_nextcloud and a.talk_enabled and _ask_yes_no(
            input_fn, "Run the Talk signaling server?", "signaling" in kept, out=out,
        ):
            profiles.append("signaling")
        if _ask_yes_no(
            input_fn, "Run the WhatsApp (Baileys) sidecar?", "whatsapp-baileys" in kept, out=out,
        ):
            profiles.append("whatsapp-baileys")
    elif not profiles:
        profiles = list(a.profiles)
    a.profiles = tuple(profiles)
    _collect_vpn(a, flag, secret, input_fn=input_fn, out=out, interactive=interactive)
    _refuse_on(a)
    return a


def _write_secret_file(path: Path, value: str) -> None:
    """Write one credential file, 0400 from creation.

    Replaced rather than rewritten, because the existing file is 0400 and
    opening it for writing would need a chmod first. The owner is whoever runs
    this: inside the image that is uid 10001, which is the one reader.
    """
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value)


def _read_secret_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _ensure_master_key(path: Path, out) -> None:
    """Create ``/data/.secret_key`` (0600) unless a usable one is there.

    Never replaced: every credential in the secrets table is encrypted under
    it. The same rule the entrypoint applies when it finds none.
    """
    from istota.credentials.store import _MIN_KEY_LEN  # noqa: PLC0415

    if len(_read_secret_file(path)) >= _MIN_KEY_LEN:
        out(f"  Keeping the existing master key at {path}.")
        return
    if path.exists():
        raise SetupError(
            f"{path} exists but holds no usable key. Move it aside yourself; "
            "setup does not replace a master key."
        )
    _write_private(path, secrets.token_hex(32))


def _carry_forward_session_secret(a: ContainerAnswers, config_path: Path, secrets_dir: Path | None) -> None:
    """Keep the web session key a previous run wrote, so a re-run does not
    sign every user out. From the secrets file, else the config."""
    import tomli  # noqa: PLC0415

    prior = ""
    if secrets_dir is not None:
        prior = _read_secret_file(secrets_dir / "istota_web_session_secret_key")
    if not prior:
        try:
            with open(config_path, "rb") as fh:
                prior = str(tomli.load(fh).get("web", {}).get("session_secret_key") or "")
        except (OSError, ValueError):
            prior = ""
    a.session_secret = prior.strip() or secrets.token_hex(32)


def _carry_forward_browser_api_token(a: ContainerAnswers, secrets_dir: Path | None) -> None:
    """The daemon and the browser read one file, so a re-run keeps its value."""
    prior = ""
    if secrets_dir is not None:
        prior = _read_secret_file(secrets_dir / "istota_browser_api_token")
    a.browser_api_token = prior.strip() or secrets.token_hex(32)


#: VNC authentication reads a password's first eight characters. Letters and
#: digits leave nothing x11vnc's password file reads as other than a password
#: (a leading `#`, its `__SKIP__`-style markers). `host/istota-stack`'s
#: `generated_secret_value` makes the same shape; tests hold both.
VNC_PASSWORD_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"


def new_vnc_password() -> str:
    return "".join(secrets.choice(VNC_PASSWORD_ALPHABET) for _ in range(8))


def _carry_forward_browser_vnc_password(a: ContainerAnswers, secrets_dir: Path | None) -> None:
    """A re-run keeps the password, which whoever opens a console types (#1245)."""
    prior = ""
    if secrets_dir is not None:
        prior = _read_secret_file(secrets_dir / "istota_browser_vnc_password")
    a.browser_vnc_password = prior.strip() or new_vnc_password()


def run_container_setup(args, *, input_fn, out, getpass_fn) -> int:
    """The container half. Returns a process exit code."""
    data_dir = Path(getattr(args, "data_dir", None) or CONTAINER_DATA_DIR)
    vm_dir = Path(args.vm_dir) if getattr(args, "vm_dir", None) else None
    config_path = data_dir / "config" / "config.toml"
    secrets_dir = vm_dir / "secrets" if vm_dir is not None else None

    if config_path.exists() and not getattr(args, "force", False):
        if getattr(args, "yes", False):
            raise SetupError(
                f"{config_path} already exists and is yours now; edit it, or re-run "
                "with --force to replace it."
            )
        if not _ask_yes_no(input_fn, f"{config_path} exists. Replace it?", False, out=out):
            out("Setup aborted; the existing config is untouched.")
            return 1

    prior = None
    try:
        prior = prior_answers(data_dir, vm_dir)
    except PriorConfigUnreadable as exc:
        out(f"  {exc}; starting from first-run defaults.")
    a = collect_container_answers(
        args, input_fn=input_fn, out=out, getpass_fn=getpass_fn,
        current_storage=current_storage(vm_dir), prior=prior, forwarded_port=forwarded_port(vm_dir),
        on_desktop_app=desktop_app(vm_dir),
    )
    write_container_setup(a, data_dir=data_dir, vm_dir=vm_dir, out=out, backup=RERUN_CONFIG_BACKUPS)

    out("")
    out("Setup complete.")
    out(f"  Config:  {config_path} (yours to edit; nothing regenerates it)")
    out(f"  Admins:  {config_path.parent / 'admins'}")
    if vm_dir is not None:
        out(f"  Stack:   {vm_dir / '.env'}, {vm_dir / 'host.env'}, {secrets_dir}/")
    out(f"  First admin: {a.user_id}")
    if a.developer_enabled:
        out("  Git:     each user connects their own Git account in Settings > Connections")
    return 0


def _stage_rclone_conf(a: ContainerAnswers, vm_dir: Path, secrets_dir: Path, out) -> None:
    """``rclone.conf`` for the VM's Nextcloud mount, staged for ``istota-stack``
    to install. The password is this run's answer, else the one a previous run
    left in the secrets file, which the loop above kept.

    ``istota-stack`` copies the installed file into the staging directory, and
    one that already says the same thing is kept byte for byte: the obscured
    password is salted, and ``provision.sh --digest`` hashes the file (#720)."""
    password = a.nextcloud_app_password or _read_secret_file(secrets_dir / "istota_nextcloud_app_password")
    if not password:
        out("  No Nextcloud app password, so no rclone.conf was written; the mount needs one.")
        return
    path = vm_dir / "rclone.conf"
    try:
        existing = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        existing = None
    try:
        text = webdav_remote_for(
            existing, RCLONE_REMOTE, a.nextcloud_url, a.nextcloud_username, password,
            dav_prefix=a.nextcloud_dav_prefix,
        )
    except ValueError as exc:
        raise SetupError(f"The Nextcloud answers cannot go into rclone.conf: {exc}.") from None
    _write_private(path, text)


def _keep_pre_providers_copy(config_path: Path) -> None:
    """Copy a config that still names native's endpoint in ``[brain.native]``
    to ``config.toml.pre-providers``, once, before it is replaced.

    The release before providers reads neither ``[providers]`` nor a provider
    id in ``[brain.native] provider``, so a rollback across it restores this.
    """
    import tomli  # noqa: PLC0415

    copy_path = config_path.with_name("config.toml.pre-providers")
    if copy_path.exists() or not config_path.is_file():
        return
    try:
        text = config_path.read_text(encoding="utf-8")
        native = tomli.loads(text).get("brain", {}).get("native", {})
    except (OSError, UnicodeDecodeError, tomli.TOMLDecodeError, AttributeError):
        return
    if not isinstance(native, dict) or "base_url" not in native:
        return
    _write_private(copy_path, text)


def _vpn_keys_of_another_provider(a: ContainerAnswers, config_path: Path) -> bool:
    """Whether the key files on disk belong to a provider these answers replace."""
    import tomli  # noqa: PLC0415

    try:
        vpn = tomli.loads(config_path.read_text(encoding="utf-8")).get("vpn")
    except (OSError, UnicodeDecodeError, tomli.TOMLDecodeError):
        return False
    before = vpn.get("provider") if isinstance(vpn, dict) else ""
    return bool(before and a.vpn_provider and before != a.vpn_provider)


def write_container_setup(
    a: ContainerAnswers, *, data_dir: Path, vm_dir: Path | None, out, backup: int | None = None,
) -> None:
    """Write everything a set of answers decides, for either front end.

    ``config.toml``, ``admins``, ``managed.json`` and the master key under ``data_dir``; with a
    ``vm_dir``, the credential files and the staged ``.env`` and ``host.env``,
    plus ``rclone.conf`` when the workspace is the Nextcloud mount.
    Validation is the caller's: this writes what it is given.

    ``backup`` set, a config.toml already there is kept as
    ``config.toml.bak.<stamp>`` first, the newest ``backup`` of them kept.
    """
    config_path = data_dir / "config" / "config.toml"
    secrets_dir = vm_dir / "secrets" if vm_dir is not None else None
    _carry_forward_session_secret(a, config_path, secrets_dir)
    _carry_forward_browser_api_token(a, secrets_dir)
    _carry_forward_browser_vnc_password(a, secrets_dir)

    # Read before the config that says so is replaced.
    replaced_keys = tuple(VPN_KEY_FIELDS) if _vpn_keys_of_another_provider(a, config_path) else ()
    if secrets_dir is not None and a.vpn_private_key:
        key_file, preshared_file = VPN_KEY_FIELDS
        stored = _read_secret_file(secrets_dir / key_file)
        if stored and stored != a.vpn_private_key:
            replaced_keys = (*replaced_keys, preshared_file)

    config_path.parent.mkdir(parents=True, exist_ok=True)
    inline = secrets_dir is None
    from istota import apply

    text = render_container_config(a, inline_credentials=inline)
    _keep_pre_providers_copy(config_path)
    if backup and config_path.exists():
        apply.write_config_with_backup(config_path, text, backup, scrub=False)
    else:
        _write_private(config_path, text)
    _ensure_admins_file(config_path.parent / "admins", a.user_id, out=out)
    # Setup hands every resource to whoever edits next; a management plan
    # claims its own back on its next run.

    apply.write_managed(config_path.parent, {name: (False, "setup") for name in apply.MANAGED_RESOURCES})
    _ensure_master_key(data_dir / ".secret_key", out)

    if vm_dir is not None:
        secrets_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(secrets_dir, 0o700)
        for name, value in container_secret_values(a).items():
            path = secrets_dir / name
            # An empty answer on a re-run is a credential this run was not
            # given, not one to delete: keep what a previous run wrote. The
            # keys of a VPN provider that was replaced are of no use to the
            # new one, and a stale preshared key stops its tunnel; so does one
            # left beside another private key.
            if not value and name not in replaced_keys and _read_secret_file(path):
                out(f"  Keeping the existing {name}; delete the file to remove it.")
                continue
            _write_secret_file(path, value)
        for name, render in ((".env", render_stack_env), ("host.env", render_host_env)):
            path = vm_dir / name
            existing = path.read_text(encoding="utf-8") if path.exists() else ""
            path.write_text(render(a, existing), encoding="utf-8")
        if a.workspace_is_mount:
            _stage_rclone_conf(a, vm_dir, secrets_dir, out)
    else:
        if a.brain_kind != "native" and a.claude_code_oauth_token:
            out(
                "  The Claude Code token has no config key; without --vm-dir it was not "
                "written. Put it in the stack's secrets/ directory."
            )
        if a.anthropic_listing_key:
            out(
                "  The model-listing key is read from a file only; without --vm-dir it was "
                "not written. Put it in the stack's secrets/istota_anthropic_listing_key."
            )
        for name, field_name in VPN_KEY_FIELDS.items():
            if getattr(a, field_name):
                out(
                    "  The VPN's keys are read from files only; without --vm-dir this one was "
                    f"not written. Put it in the stack's secrets/{name}."
                )


# ===========================================================================
# The rollback snapshot of a web re-run
# ===========================================================================

#: The files under config/ a web Finish changes and a snapshot holds; the
#: secret files are the rest. `admins` and the master key are never rewritten.
SNAPSHOT_CONFIG_FILES = ("config.toml", "managed.json")


def _read_regular_file(path: Path) -> bytes | None:
    """``path``'s bytes, or None when there is no file. A link, a directory or
    anything else that is not a regular file is refused: the snapshot copies
    what setup wrote and nothing a link points at."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SetupError(f"{path} is a link; setup does not follow one.") from None
        raise SetupError(f"Could not read {path}: {exc.strerror}.") from None
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise SetupError(f"{path} is not a regular file.")
        return fh.read()


def _read_secret_dir(secrets_dir: Path) -> dict[str, bytes]:
    """Every file under ``secrets_dir`` by name, each through ``_read_regular_file``."""
    if not os.path.lexists(secrets_dir):
        return {}
    if secrets_dir.is_symlink() or not secrets_dir.is_dir():
        raise SetupError(f"{secrets_dir} is a link or not a directory; setup does not follow one.")
    files = {}
    for path in sorted(secrets_dir.iterdir()):
        data = _read_regular_file(path)
        if data is not None:
            files[path.name] = data
    return files


def _write_new_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(data)


def snapshot_for_rerun(snapshot_dir: Path, data_dir: Path, secrets_dir: Path) -> None:
    """Copy what a web re-run's Finish may change into ``snapshot_dir`` (0700,
    files 0600): ``config.toml``, ``managed.json`` and every secret file.

    Built beside its destination and renamed into place, so a snapshot that
    exists is a whole one. An existing snapshot is refused rather than
    replaced: it is the only copy of a setup an earlier run did not finish.
    """
    snapshot_dir = Path(snapshot_dir)
    if os.path.lexists(snapshot_dir):
        raise SetupError(
            f"A snapshot from an earlier re-run is at {snapshot_dir}. Put it back with "
            f"`istota setup --restore {snapshot_dir}`, or remove it, then try again."
        )
    config_dir = Path(data_dir) / "config"
    files = {name: _read_regular_file(config_dir / name) for name in SNAPSHOT_CONFIG_FILES}
    if files["config.toml"] is None:
        raise SetupError(f"There is no {config_dir / 'config.toml'} to snapshot.")
    secret_files = _read_secret_dir(Path(secrets_dir))

    partial = Path(tempfile.mkdtemp(prefix=f"{snapshot_dir.name}.partial.", dir=snapshot_dir.parent))
    try:
        os.chmod(partial, 0o700)
        for name, data in files.items():
            if data is not None:
                _write_new_private(partial / name, data)
        (partial / "secrets").mkdir(mode=0o700)
        for name, data in secret_files.items():
            _write_new_private(partial / "secrets" / name, data)
        os.rename(partial, snapshot_dir)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise


def restore_rerun_snapshot(snapshot_dir: Path, data_dir: Path, secrets_dir: Path) -> None:
    """Put back what ``snapshot_for_rerun`` took, then remove the snapshot.

    The config files go back through the writer the config editor uses and
    the secret files through ``_write_secret_file``; a config file or a secret
    file the snapshot does not have is removed, so the set is the snapshot's.
    Everything is read before anything is written.
    """
    snapshot_dir = Path(snapshot_dir)
    if snapshot_dir.is_symlink() or not snapshot_dir.is_dir():
        raise SetupError(f"{snapshot_dir} is not a setup snapshot.")
    files = {name: _read_regular_file(snapshot_dir / name) for name in SNAPSHOT_CONFIG_FILES}
    if files["config.toml"] is None or not (snapshot_dir / "secrets").is_dir():
        raise SetupError(f"{snapshot_dir} is not a setup snapshot: it has no config.toml or secrets/.")
    secret_files = _read_secret_dir(snapshot_dir / "secrets")
    try:
        secret_text = {name: data.decode("utf-8") for name, data in secret_files.items()}
    except UnicodeDecodeError:
        raise SetupError(f"A secret file in {snapshot_dir} is not text; restore it by hand.") from None

    from istota import apply  # noqa: PLC0415

    config_dir = Path(data_dir) / "config"
    for name, data in files.items():
        if data is None:
            (config_dir / name).unlink(missing_ok=True)
        else:
            apply.write_private(config_dir / name, data)
    secrets_dir = Path(secrets_dir)
    secrets_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(secrets_dir, 0o700)
    for name, text in secret_text.items():
        _write_secret_file(secrets_dir / name, text)
    for path in secrets_dir.iterdir():
        if path.name not in secret_text:
            path.unlink()
    shutil.rmtree(snapshot_dir)


def run_rerun_snapshot(args, *, out) -> int:
    """``istota setup --snapshot DIR`` / ``--restore DIR``, run as uid 10001
    by ``istota-stack setup --web --force`` around the setup server."""
    snapshot, restore = getattr(args, "snapshot", None), getattr(args, "restore", None)
    if snapshot and restore:
        raise SetupError("--snapshot and --restore are two steps; give one.")
    if getattr(args, "web", False):
        raise SetupError("--snapshot and --restore do not go with --web.")
    setup_shape(args)
    if not getattr(args, "vm_dir", None):
        raise SetupError("--snapshot and --restore need --vm-dir, whose secrets/ they cover.")
    data_dir = Path(getattr(args, "data_dir", None) or CONTAINER_DATA_DIR)
    secrets_dir = Path(args.vm_dir) / "secrets"
    if snapshot:
        snapshot_for_rerun(Path(snapshot), data_dir, secrets_dir)
        out(f"Took a snapshot of the setup files at {snapshot}.")
    else:
        restore_rerun_snapshot(Path(restore), data_dir, secrets_dir)
        out(f"Put the setup files back from {restore}.")
    return 0


# ===========================================================================
# An install moved into the Mac app
# ===========================================================================


def _installed_document(config_path: Path) -> dict:
    """The install's ``config.toml``, for a run that edits it in place."""
    import tomli  # noqa: PLC0415

    if not config_path.is_file():
        raise SetupError(f"There is no {config_path}: no install to change. Nothing was changed.")
    try:
        return tomli.loads(config_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, tomli.TOMLDecodeError) as exc:
        raise SetupError(f"{config_path} does not parse ({exc}). Nothing was changed.") from None


def adopt_desktop_app(data_dir: Path, vm_dir: Path, *, out) -> None:
    """Give a local install moved into the Mac app what the app's own setup
    writes, added to what is there.

    The Mac's `istota-stack restore` and `import-standalone`, made from an
    appliance, run this once the backup or the standalone install is in
    place: host.env's ISTOTA_DESKTOP_APP, `.env`'s session-cookie value for
    local ingress (`web_insecure_cookies`), and `local_code` added to
    `[web] auth` (`ContainerAnswers.web_auth`'s rule for a new install). The
    config goes through apply's planner, so it is validated by loading it and
    the old file is kept as a backup. A config that cannot take the codes is
    left as it is and the reason printed: the install keeps its own sign-in,
    and the env files still change, since neither needs the codes.
    """
    host_path, env_path = vm_dir / "host.env", vm_dir / ".env"
    host_text = host_path.read_text(encoding="utf-8") if host_path.is_file() else ""
    ingress = _host_env_value(host_text, "INGRESS")
    if ingress != "local":
        raise SetupError(
            f"host.env's INGRESS is {ingress or 'not set'}; only a local install, on this Mac's "
            "loopback, can be the Mac app's. Nothing was changed."
        )
    config_path = data_dir / "config" / "config.toml"
    document = _installed_document(config_path)

    host_path.write_text(merge_env_text(host_text, {"ISTOTA_DESKTOP_APP": "1"}, _HOST_ENV_HEADER), encoding="utf-8")
    out("  host.env: ISTOTA_DESKTOP_APP=1")
    env_text = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
    cookies = {"ISTOTA_WEB_INSECURE_COOKIES": web_insecure_cookies(ingress)}
    env_path.write_text(merge_env_text(env_text, cookies, _STACK_ENV_HEADER), encoding="utf-8")
    out(f"  .env: ISTOTA_WEB_INSECURE_COOKIES={cookies['ISTOTA_WEB_INSECURE_COOKIES']}")
    _add_login_codes(document, config_path, data_dir, forwarded_port(vm_dir), out=out)


def _login_code_user_refusal(document: dict, data_dir: Path) -> str | None:
    """Why `istota web login-code` with no --user would fail on this install,
    which is how the app asks: the one user with a profile and a web identity."""
    import sqlite3  # noqa: PLC0415

    from istota.webui import auth as web_auth  # noqa: PLC0415

    configured = document.get("db_path", CONTAINER_DB_PATH)
    if not isinstance(configured, str):
        return "db_path is not a path"
    db_path = container_db_path(data_dir, configured)
    if not db_path.is_file():
        return f"there is no database at {db_path}"
    try:
        web_auth.local_login_user(db_path)
    except ValueError as exc:
        return str(exc)
    except sqlite3.Error as exc:
        return f"the database could not be read ({type(exc).__name__})"
    return None


def _login_code_hostname(document: dict, port: int) -> tuple[str | None, str | None]:
    """The `[site] hostname` the codes need, and why there is none.

    An older local install has a bare `localhost`, or a port other than the
    one Lima forwards; the app opens `localhost:<forwarded port>`, so that is
    the hostname. Any other name is left alone.
    """
    from istota.config import local_login_hosts  # noqa: PLC0415

    site = document.get("site", {})
    hostname = site.get("hostname", "") if isinstance(site, dict) else None
    if not isinstance(hostname, str):
        return None, "[site] hostname is not a string"
    lowered = hostname.strip().lower()
    if port and (lowered == "localhost" or lowered.startswith("localhost:")):
        return f"localhost:{port}", None
    if local_login_hosts(hostname):
        return hostname, None
    why = f"[site] hostname is {hostname!r} and the codes need localhost:<port>, the address the app opens"
    if lowered == "localhost":
        why += "; host.env has no LOCAL_FORWARD_PORT to give it"
    return None, why


def _add_login_codes(document: dict, config_path: Path, data_dir: Path, port: int, *, out) -> None:
    from istota import apply  # noqa: PLC0415
    from istota.config import WEB_AUTH_METHODS  # noqa: PLC0415

    keeps = "this install keeps its own sign-in"
    web = document.setdefault("web", {})
    raw = web.get("auth", ["nextcloud"]) if isinstance(web, dict) else None
    methods = raw.split(",") if isinstance(raw, str) else raw
    if not isinstance(methods, list) or not all(isinstance(m, str) for m in methods):
        out(f"  Not turning on the app's login codes: [web] auth is not a list of methods; {keeps}.")
        return
    methods = [m.strip().lower() for m in methods if m.strip()]
    if "local_code" in methods:
        out("  [web] auth already has local_code.")
        return
    if "none" in methods or not set(methods) <= set(WEB_AUTH_METHODS):
        out(f"  Not turning on the app's login codes: [web] auth is {methods}; {keeps}.")
        return
    refusal = _login_code_user_refusal(document, data_dir)
    if refusal:
        out(f"  Not turning on the app's login codes: {refusal}; {keeps}.")
        return
    hostname, refusal = _login_code_hostname(document, port)
    if refusal:
        out(f"  Not turning on the app's login codes: {refusal}; {keeps}.")
        return
    site = document.setdefault("site", {})
    renamed = site.get("hostname") != hostname
    site["hostname"] = hostname
    web["auth"] = ["local_code", *methods]
    try:
        section = apply.plan_config(document, config_path, backup=RERUN_CONFIG_BACKUPS)
    except apply.PlanError as exc:
        out(f"  Not turning on the app's login codes: {exc}; {keeps}.")
        return
    if section.changed and section.write is not None:
        section.write()
    if renamed:
        out(f"  [site] hostname: {hostname}")
    out(f"  [web] auth: {web['auth']}")


def run_desktop_app(args, *, out) -> int:
    """``istota setup --desktop-app --vm-dir /vm``, run as uid 10001 by
    ``istota-stack setup --desktop-app``, which installs the staged files."""
    if getattr(args, "web", False) or getattr(args, "force", False):
        raise SetupError("--desktop-app changes an existing install by itself; it takes no --web or --force.")
    setup_shape(args)
    if not getattr(args, "vm_dir", None):
        raise SetupError("--desktop-app needs --vm-dir, whose host.env and .env it changes.")
    data_dir = Path(getattr(args, "data_dir", None) or CONTAINER_DATA_DIR)
    out("Making this install the Mac app's:")
    adopt_desktop_app(data_dir, Path(args.vm_dir), out=out)
    return 0


# ===========================================================================
# A local install moved to another port
# ===========================================================================


def _refuse_other_ingress(host_text: str) -> None:
    ingress = _host_env_value(host_text, "INGRESS")
    if ingress not in ("", "local"):
        raise SetupError(
            f"host.env's INGRESS is {ingress}; only a local install is served at localhost:<port>. "
            "Nothing was changed."
        )


def _installed_site(config_path: Path) -> tuple[dict, dict, dict]:
    """The install's config with its `[site]`, made when absent, and `[web]`."""
    document = _installed_document(config_path)
    site, web = document.setdefault("site", {}), document.get("web", {})
    if not isinstance(site, dict) or not isinstance(web, dict):
        raise SetupError(f"[site] or [web] in {config_path} is not a table. Nothing was changed.")
    return document, site, web


def _rewrite_installed_config(config_path: Path, document: dict) -> None:
    """Replace the config with ``document``, a backup kept."""
    from istota import apply  # noqa: PLC0415

    # The comment at the top says who owns the file, which has not changed.
    head = itertools.takewhile(
        lambda line: not line.strip() or line.startswith("#"),
        config_path.read_text(encoding="utf-8").splitlines(keepends=True),
    )
    apply.write_config_with_backup(
        config_path, "".join(head) + toml_write.dumps(document), RERUN_CONFIG_BACKUPS, scrub=False,
    )


def move_local_port(data_dir: Path, vm_dir: Path, port: int, *, out) -> None:
    """Move a local install to ``localhost:<port>``, every other setting kept.

    What holds the port: ``[site] hostname``, the Nextcloud redirect address
    when it is at that hostname or its ``127.0.0.1``, ``.env``'s DOMAIN and
    NGINX_PUBLISH, and host.env's DOMAIN and LOCAL_FORWARD_PORT. A re-run of the questions
    would write the config anew and reset what no question covers (#1363).

    The config is not validated as a plan is: the new hostname is one every
    config accepts, and a value the running daemon only warns about must not
    stop a port change.
    """
    from .config import SITE_TUNNELS, loopback_address  # noqa: PLC0415 - keep the import graph lean

    host_path, env_path = vm_dir / "host.env", vm_dir / ".env"
    host_text = host_path.read_text(encoding="utf-8") if host_path.is_file() else ""
    _refuse_other_ingress(host_text)
    config_path = data_dir / "config" / "config.toml"
    document, site, web = _installed_site(config_path)

    hostname, old = local_address(port), site.get("hostname")
    redirect = "http://{}/istota/callback"
    changed = old != hostname
    site["hostname"] = hostname
    if changed and isinstance(old, str):
        moved = {
            redirect.format(old): redirect.format(hostname),
            redirect.format(loopback_address(old)): redirect.format(loopback_address(hostname)),
        }
        # A hostname that is 127.0.0.1 itself has one entry, the new address.
        redirect_uri = web.get("oauth2_redirect_uri")
        if redirect_uri in moved:
            web["oauth2_redirect_uri"] = moved[redirect_uri]

    values = stack_env_values(ContainerAnswers(hostname=hostname, ingress="local"))
    env_text = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
    owned = {key: values[key] for key in ("DOMAIN", "NGINX_PUBLISH")}
    env_path.write_text(merge_env_text(env_text, owned, _STACK_ENV_HEADER), encoding="utf-8")
    host_owned = {"DOMAIN": values["DOMAIN"], "LOCAL_FORWARD_PORT": str(port)}
    host_path.write_text(merge_env_text(host_text, host_owned, _HOST_ENV_HEADER), encoding="utf-8")
    if changed:
        _rewrite_installed_config(config_path, document)
    out(f"  [site] hostname: {hostname}")
    out(f"  .env: NGINX_PUBLISH={owned['NGINX_PUBLISH']}")
    # The stack's own tunnel reaches nginx on its network, not at this port.
    if site.get("public_hostname") and site.get("tunnel") not in SITE_TUNNELS:
        out(
            f"  Point the proxy or tunnel in front of https://{site['public_hostname']} "
            f"at http://{loopback_address(hostname)} on this machine."
        )


def run_forwarded_port(args, *, out) -> int:
    """``istota setup --forwarded-port N --vm-dir /vm``, run as uid 10001 by
    ``istota-stack setup --forwarded-port N``, which installs the staged files."""
    if getattr(args, "web", False) or getattr(args, "force", False):
        raise SetupError("--forwarded-port changes an existing install by itself; it takes no --web or --force.")
    setup_shape(args)
    if not getattr(args, "vm_dir", None):
        raise SetupError("--forwarded-port needs --vm-dir, whose host.env and .env it changes.")
    if not 1 <= args.forwarded_port <= 65535:
        raise SetupError(f"--forwarded-port takes a port from 1 to 65535, not {args.forwarded_port}.")
    data_dir = Path(getattr(args, "data_dir", None) or CONTAINER_DATA_DIR)
    out(f"Moving this install to localhost:{args.forwarded_port}; every other setting stays:")
    move_local_port(data_dir, Path(args.vm_dir), args.forwarded_port, out=out)
    return 0


# ===========================================================================
# A local install given a public address
# ===========================================================================

#: ``--public-front``, and the `[site] tunnel` each one writes.
PUBLIC_FRONTS = {"cloudflare": "cloudflare", "proxy": ""}
#: What ``setup --public-address`` exits with when it changed the config. Not
#: 2, which is argparse's.
PUBLIC_ADDRESS_CHANGED = 3


def _config_at_public_name(document: dict, name: str, tunnel: str):
    """The loaded config as the daemon would have it at ``name``, by the loader's own rules."""
    import copy  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    from istota import config as istota_config  # noqa: PLC0415
    from istota.config_mapper import collect_problems  # noqa: PLC0415

    # Without the name the file has now, which may be what is being corrected.
    current = copy.deepcopy(document)
    for key in ("public_hostname", "tunnel"):
        current["site"].pop(key, None)
    with tempfile.TemporaryDirectory(prefix="istota-setup-") as scratch, collect_problems():
        path = Path(scratch) / "config.toml"
        path.write_text(toml_write.dumps(current), encoding="utf-8")
        try:
            config = istota_config.load_config(path, apply_db_overlays=False)
        except Exception as exc:  # noqa: BLE001 - its text may hold a credential
            raise SetupError(
                f"config.toml does not load ({type(exc).__name__}), so the stack cannot run on it. "
                "Nothing was changed."
            ) from None
    config.site.public_hostname, config.site.tunnel = name, tunnel
    try:
        istota_config._validate_public_hostname(config)
        istota_config._validate_sharing_ocm(config)
    except ValueError as exc:
        raise SetupError(f"{exc}. Nothing was changed.") from None
    return config


def _outside_sign_in_refusal(config, data_dir: Path) -> str | None:
    """Why nobody could sign in at the public name, or None when somebody can.

    The login codes work at `localhost` alone. Nextcloud needs its OAuth
    client. Email needs one enabled user with a password, or mail to send a
    code or a reset link with.
    """
    from istota import user_profiles  # noqa: PLC0415
    from istota.db import database_present  # noqa: PLC0415
    from istota.webui import auth as web_auth  # noqa: PLC0415

    if config.web.has_method("nextcloud") and config.web.oauth2_client_id:
        return None
    if not config.web.has_method("email"):
        return (
            f"[web] auth is {', '.join(config.web.auth) or 'empty'}, so nobody could sign in from outside. "
            "Turn on email sign-in on the admin Configuration page (`email` in [web] auth), then give a "
            "user a password with `istota auth set-password USER`"
        )
    db_path = container_db_path(data_dir, str(config.db_path))
    try:
        if not database_present(db_path):
            raise FileNotFoundError(str(db_path))
        profiles = user_profiles.list_profiles(db_path)
        enabled = [row for row in web_auth.list_identities(db_path) if row.user_id in profiles and not row.disabled]
    except Exception as exc:  # noqa: BLE001 - whatever stopped it, nobody was found
        return (
            f"the sign-in accounts could not be read ({type(exc).__name__}). Start the stack once with "
            "`istota-stack up`, then try again"
        )
    if not enabled:
        return (
            "no user has an enabled email sign-in, so nobody could sign in from outside. Add one with "
            "`istota auth add USER --email ADDRESS`, then `istota auth set-password USER`"
        )
    if config.email.enabled or any(row.password_hash for row in enabled):
        return None
    return (
        "no user has a password and this install sends no mail, so nobody could sign in from outside. "
        f"Set a password with `istota auth set-password {enabled[0].user_id}`"
    )


def _public_address_guide(config) -> list[str]:
    """What is left to do outside this install for ``config``'s public name."""
    from istota.doctor import TUNNEL_SERVICE_URL, own_front_service  # noqa: PLC0415

    name = config.site.public_hostname
    if config.site.tunnel:
        lines = [
            "In the Cloudflare dashboard, on this tunnel's Routes tab, add a published application:",
            f"  Hostname:     {name}",
            f"  Service URL:  {TUNNEL_SERVICE_URL}",
            "Enter the Service URL exactly like this. It works only inside the tunnel, so a browser cannot open it.",
            "Leave its HTTP Host Header setting empty.",
        ]
    else:
        lines = [
            f"What your proxy or tunnel has to do for https://{name}:",
            f"  Terminate TLS for {name}.",
            f"  Send its requests to {own_front_service(config)} on this machine.",
            "  Pass the Host header on unchanged.",
            "  Send X-Forwarded-For with the visitor's address and X-Forwarded-Proto with the scheme they used.",
        ]
    if config.web.has_method("email"):
        lines.append("Anyone can open the sign-in page there: change a password that was only good enough for this computer.")
    if config.web.has_method("nextcloud"):
        lines += [
            "For sign-in with Nextcloud at this name, its OAuth client needs this redirect address:",
            f"  https://{name}/istota/callback",
            f"It takes one address, so sign-in with Nextcloud then stops working at {config.site.hostname}.",
        ]
    return lines


def set_public_address(data_dir: Path, vm_dir: Path, name: str | None, front: str, *, out) -> bool:
    """Serve a local install at ``name`` too, or at `localhost` alone with None.

    `[site] public_hostname` and `[site] tunnel` change and nothing else does.
    Returns whether the config changed. Raises `SetupError`, with nothing
    written, for a name or an install this cannot be done with; turning it off
    is refused by none of that.
    """
    config_path = data_dir / "config" / "config.toml"
    document, site, _web = _installed_site(config_path)
    before = dict(site)
    guide: list[str] = []
    if name is None:
        site.pop("public_hostname", None)
        site.pop("tunnel", None)
    else:
        host_path = vm_dir / "host.env"
        _refuse_other_ingress(host_path.read_text(encoding="utf-8") if host_path.is_file() else "")
        config = _config_at_public_name(document, name, PUBLIC_FRONTS[front])
        refusal = _outside_sign_in_refusal(config, data_dir)
        if refusal:
            raise SetupError(f"{refusal}. Nothing was changed.")
        site["public_hostname"] = config.site.public_hostname
        site["tunnel"] = config.site.tunnel
        if not config.site.tunnel:
            del site["tunnel"]
        guide = _public_address_guide(config)
    changed = site != before
    if changed:
        _rewrite_installed_config(config_path, document)
    for line in guide:
        out(line)
    return changed


def run_public_address(args, *, out) -> int:
    """``istota setup --public-address NAME --public-front FRONT`` and
    ``--no-public-address``, run as uid 10001 by ``istota-stack public-address``.

    Exits 0 when nothing changed, `PUBLIC_ADDRESS_CHANGED` when the config did
    and 78 on a refusal. stdout is what is left to do outside the install.
    """
    name, front = getattr(args, "public_address", None), getattr(args, "public_front", None)
    if getattr(args, "web", False) or getattr(args, "force", False):
        raise SetupError("--public-address changes an existing install by itself; it takes no --web or --force.")
    if (name is None) != bool(getattr(args, "no_public_address", False)) or (name is None) != (front is None):
        raise SetupError("Give --public-address NAME with --public-front, or --no-public-address alone.")
    setup_shape(args)
    if not getattr(args, "vm_dir", None):
        raise SetupError("--public-address needs --vm-dir, whose host.env it reads.")
    data_dir = Path(getattr(args, "data_dir", None) or CONTAINER_DATA_DIR)
    try:
        changed = set_public_address(data_dir, Path(args.vm_dir), name, front or "", out=out)
    except SetupError as exc:
        raise SetupRefusal(str(exc)) from None
    return PUBLIC_ADDRESS_CHANGED if changed else 0
