"""Where the browser stack's noVNC console listens, and whether it has a password.

The browser container holds a persistent, logged-in Chrome profile. noVNC
serves an *interactive* view of that Chrome — not an API, a console. So two
properties decide whether that console is a hole: which address the port is
published on, and whether x11vnc was given a password.

Both were wrong by default (ISSUE-297). The port was published on ``0.0.0.0``
while the browser's own API port on the line directly above was correctly bound
to ``127.0.0.1``, and the browser container gives x11vnc a password only
when ``VNC_PASSWORD`` is non-empty. A default deployment therefore published an
unauthenticated interactive console of a logged-in browser on every interface.

**The fix is not "bind to localhost".** Reaching that console over a VPN is the
reason it exists — it is how you see what the browser is doing when something
goes wrong. Hardcoding ``0.0.0.0`` is wrong; hardcoding ``127.0.0.1`` is wrong
in the other direction and would quietly remove a working troubleshooting path.
So the address is a variable that defaults to loopback.

What this file cannot see: whether the host firewall independently blocks the
port, and whether Docker's own DNAT rules bypass that firewall. Both are real
and neither is knowable from a compose file. Binding the publish address is
what makes the answer not depend on them.
"""

from __future__ import annotations

import ipaddress
import re
import tomllib
from pathlib import Path

import pytest
import yaml


REPO = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO / "docker" / "browser" / "entrypoint.sh"

# Every compose source that publishes this console. It was three once (the
# Ansible template and a standalone browser compose file beside this one), and
# fixing only one left the others publishing an unauthenticated console on
# every interface — the shape of defect this file exists for.
COMPOSE_SOURCES = {
    "docker-full": REPO / "docker" / "docker-compose.yml",
}

# A quoted list entry under `ports:`. The spec inside is split separately,
# because a naive split on ":" is wrong in both directions here: a compose
# `${BROWSER_VNC_BIND:-127.0.0.1}` contains a colon of its own, and an IPv6
# host address contains several. Getting this wrong fails open — the port
# simply is not found, and a check that cannot see a port reports no problem
# with it.
_PORT_LINE = re.compile(r'^\s*-\s*"([^"]+)"', re.M)
_ATOM = re.compile(r"\$\{[^}]*\}|\{\{[^}]*\}\}|\[[^\]]*\]")


def _split_port_spec(spec: str) -> list[str]:
    """Split a compose port spec on its structural colons only."""
    atoms: list[str] = []

    def stash(match: re.Match) -> str:
        atoms.append(match.group(0))
        return f"\x00{len(atoms) - 1}\x00"

    masked = _ATOM.sub(stash, spec)
    return [
        re.sub(r"\x00(\d+)\x00", lambda m: atoms[int(m.group(1))], part)
        for part in masked.split(":")
    ]


def published_ports(text: str) -> dict[str, str]:
    """container port -> host bind address, as written in the source.

    A two-part spec (``"6080:6080"``) names no host address, which compose reads
    as every interface — reported as ``""`` so it is caught rather than skipped.
    """
    found: dict[str, str] = {}
    for spec in _PORT_LINE.findall(text):
        parts = _split_port_spec(spec)
        container = parts[-1].split("/")[0]
        if not container.isdigit():
            continue
        found[container] = parts[0] if len(parts) >= 3 else ""
    return found


# What compose treats as "every interface": the wildcard, and an omitted
# address. Both have to be rejected, or a spec written the other way slips past.
WIDE_OPEN = {"0.0.0.0", "", "::", "[::]"}

# The browser's own two ports. Port 80 on the full stack is the reverse proxy
# and is public on purpose, so it is not in scope here.
BROWSER_PORTS = {"6080": "noVNC console", "9223": "browser API"}


def _is_loopback(value: str) -> bool:
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


class TestTheConsoleIsNotPublishedOnEveryInterface:
    @pytest.mark.parametrize("name", sorted(COMPOSE_SOURCES))
    def test_no_browser_port_publishes_on_all_interfaces(self, name):
        """Scoped to the browser's two ports, deliberately.

        The full stack also publishes 80 with no host address, which is the
        reverse proxy and is meant to be public — asserting over *every* port
        would make this test a running argument about which services are
        allowed to face the internet, and the first response to that argument
        would be to weaken the test. The browser's console and API are not
        public under any deployment, so they are what this pins.
        """
        text = COMPOSE_SOURCES[name].read_text()
        published = published_ports(text)
        assert published, f"{name} publishes no ports — did the file move?"
        for port, what in BROWSER_PORTS.items():
            host_ip = published.get(port)
            if host_ip is None:
                continue
            assert host_ip not in WIDE_OPEN, (
                f"{name}: the {what} (port {port}) publishes on "
                f"{host_ip or 'every interface (no host address given)'}"
            )

    def test_the_console_is_published_by_every_source(self):
        """Guards the vacuous pass in the check above, which skips a port it
        cannot find — and a port it cannot find is exactly what a parser bug
        looks like."""
        for name, path in COMPOSE_SOURCES.items():
            assert "6080" in published_ports(path.read_text()), (
                f"{name} publishes no noVNC port, so every check of it above "
                "passed by skipping"
            )

    @pytest.mark.parametrize("name", sorted(COMPOSE_SOURCES))
    def test_every_source_defaults_the_console_to_loopback(self, name):
        """What has to hold is that an operator who sets nothing gets
        loopback, and one who sets an address gets that one."""
        text = COMPOSE_SOURCES[name].read_text()
        bind = published_ports(text).get("6080")
        assert bind is not None, f"{name} no longer publishes the noVNC port"
        match = re.fullmatch(r"\$\{[A-Z_]+:-([^}]+)\}", bind)
        assert match, (
            f"{name} publishes noVNC on {bind!r}, which is neither a "
            "variable with a default nor something an operator can change"
        )
        assert _is_loopback(match.group(1)), (
            f"{name} defaults the noVNC bind to {match.group(1)!r}"
        )


CONSOLE_VOLUME = "browser-console"
CONSOLE_DIR = "/run/istota-browser-console"
NGINX_TEMPLATE = REPO / "docker" / "nginx" / "istota.conf.template"


def _mount_sources(service: dict) -> dict[str, str]:
    """target -> source, for short and long volume syntax alike."""
    mounts: dict[str, str] = {}
    for entry in service.get("volumes") or []:
        if isinstance(entry, dict):
            mounts[str(entry.get("target", ""))] = str(entry.get("source", ""))
            continue
        parts = str(entry).split(":")
        if len(parts) >= 2:
            mounts[parts[1]] = parts[0]
    return mounts


class TestTheConsoleSocketVolume:
    """The web console reaches x11vnc through Unix sockets in one named volume.

    Only `browser` (which writes the sockets) and `web` (which relays them) may
    mount it. A task sandbox runs in the daemon, so a daemon mount would hand
    every live user's display to a task.
    """

    def _services(self, path: Path = COMPOSE_SOURCES["docker-full"]) -> dict:
        return yaml.safe_load(path.read_text())

    def test_the_volume_is_declared(self):
        assert CONSOLE_VOLUME in (self._services().get("volumes") or {})

    @pytest.mark.parametrize("name", ["browser", "web"])
    def test_browser_and_web_mount_it_at_the_console_dir(self, name):
        service = self._services()["services"][name]
        assert _mount_sources(service).get(CONSOLE_DIR) == CONSOLE_VOLUME

    def test_no_other_service_mounts_it(self):
        services = self._services()["services"]
        assert "daemon" in services, "the compose file has no daemon service"
        holders = {
            name for name, service in services.items()
            if CONSOLE_VOLUME in _mount_sources(service).values()
            or CONSOLE_DIR in _mount_sources(service)
        }
        assert holders == {"browser", "web"}


class TestTheConsoleRoute:
    """The exact-match nginx location for the console's websocket. `nginx -t`
    over the rendered template is the image tier's
    (`tests/image/test_nginx_ingress.py`); this reads the template text."""

    def _block(self) -> str:
        text = NGINX_TEMPLATE.read_text()
        match = re.search(
            r"^location = /istota/api/admin/browsers/console \{\n(.*?)^\}",
            text, re.M | re.S,
        )
        assert match, "no exact-match console location in the nginx template"
        return match.group(1)

    @pytest.mark.parametrize("directive", [
        "proxy_pass http://$upstream_web;",
        "proxy_http_version 1.1;",
        "proxy_set_header Upgrade $http_upgrade;",
        "proxy_set_header Connection $connection_upgrade;",
        "proxy_set_header Host $forwarded_host;",
        "proxy_set_header X-Forwarded-Proto $forwarded_proto;",
        "proxy_buffering off;",
        "proxy_read_timeout 3600s;",
    ])
    def test_the_location_forwards_the_upgrade(self, directive):
        assert directive in self._block()

    def test_a_failed_upgrade_is_not_sent_to_the_starting_page(self):
        assert "error_page" not in self._block()


def test_the_web_extra_carries_websockets():
    """The relay needs a websocket server under uvicorn. Without this the
    library reached the image only through `signaling` in `all`."""
    extras = tomllib.loads((REPO / "pyproject.toml").read_text())[
        "project"]["optional-dependencies"]
    assert any(re.match(r"websockets\b", dep) for dep in extras["web"])


def _load_pool(monkeypatch, secret_dir):
    import importlib.util
    import sys
    from unittest import mock

    monkeypatch.syspath_prepend(str(ENTRYPOINT.parent))
    spec = importlib.util.spec_from_file_location(
        "browser_pool_password_test", ENTRYPOINT.parent / "pool.py",
    )
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"chrome": mock.Mock(), spec.name: module}):
        spec.loader.exec_module(module)
    monkeypatch.setattr(module, "SECRET_DIR", secret_dir)
    return module


class TestTheBrowserStillHonoursThePassword:
    """A password the operator sets has to reach x11vnc, through a file and
    never its argv, which `ps` shows to every uid in the container and on the host."""

    def _start(self, module, password):
        from unittest import mock

        seen = {}

        def popen(args, **kwargs):
            if "-passwdfile" in args:
                path = Path(args[args.index("-passwdfile") + 1])
                seen["mode"] = path.stat().st_mode & 0o777
                seen["text"] = path.read_text()
                seen["path"] = path
            return mock.Mock()

        inst = module.BrowserInstance("alice", "/unused", ":100", 9300, 5900, 0)
        with mock.patch.dict("os.environ", {"VNC_PASSWORD": password}), \
             mock.patch.object(module, "_wait_for_display"), \
             mock.patch.object(module, "_wait_for_vnc"), \
             mock.patch.object(module.subprocess, "Popen", side_effect=popen) as spawned:
            module._start_display(inst)
        return spawned.call_args_list[-1].args[0], seen

    def test_a_password_reaches_x11vnc_in_a_private_file(self, monkeypatch, tmp_path):
        module = _load_pool(monkeypatch, tmp_path)
        args, seen = self._start(module, "test-password")
        assert "-passwd" not in args
        assert not any("test-password" in arg for arg in args)
        assert seen["text"] == "test-password\n"
        assert seen["mode"] == 0o600
        assert seen["path"].parent == tmp_path
        # Read once at x11vnc's start; gone once its listener is up.
        assert not seen["path"].exists()

    def test_no_password_gives_x11vnc_none(self, monkeypatch, tmp_path):
        module = _load_pool(monkeypatch, tmp_path)
        args, seen = self._start(module, "")
        assert "-passwd" not in args and "-passwdfile" not in args
        assert seen == {}

    @pytest.mark.parametrize("password", [
        "#hash", "a__SKIP__b", "p__EMPTY__q", "x__COMM__", "z__BEGIN_VIEWONLY__",
        "two\nlines", "cr\rhere", "   ",
    ])
    def test_a_password_the_file_would_read_otherwise_is_refused(
            self, monkeypatch, tmp_path, password):
        """x11vnc's file format skips or reinterprets these, so it could start
        with no password at all; refusing the launch fails closed."""
        module = _load_pool(monkeypatch, tmp_path)
        with pytest.raises(RuntimeError, match="VNC_PASSWORD") as raised:
            self._start(module, password)
        assert password.strip() == "" or password not in str(raised.value)
        assert list(tmp_path.iterdir()) == []


class TestEveryInstallHasAPassword:
    """#1245: on the local VM, Lima forwards the guest's loopback 6080 to the
    Mac's, so a console with no password was open to every process on the Mac.
    Each install generates a VNC password, kept as a secret file. The browser
    mounts it for x11vnc, and the noVNC page asks for it; `web` mounts it for
    the admin console's relay, which answers x11vnc itself (#1268)."""

    NAME = "istota_browser_vnc_password"

    def _services(self):
        return yaml.safe_load(COMPOSE_SOURCES["docker-full"].read_text())["services"]

    def test_the_browser_and_the_console_relay_mount_it_and_the_daemon_does_not(self):
        services = self._services()
        holders = sorted(name for name, service in services.items()
                         if self.NAME in (service.get("secrets") or []))
        assert holders == ["browser", "web"]

    def test_a_password_set_in_env_reaches_x11vnc_and_the_relay_alike(self):
        services = self._services()
        for name in ("browser", "web"):
            assert services[name]["environment"]["VNC_PASSWORD"] == "${VNC_PASSWORD:-}", name

    def test_it_is_generated_rather_than_asked_for(self):
        from istota import setup_wizard

        assert self.NAME in setup_wizard.SECRET_NAMES
        assert self.NAME in setup_wizard.GENERATED_SECRETS
        assert self.NAME in setup_wizard.CONSOLE_SECRETS

    def test_setup_generates_one_x11vnc_takes_and_a_re_run_keeps_it(self, monkeypatch, tmp_path):
        from istota import setup_wizard

        answers = setup_wizard.ContainerAnswers()
        setup_wizard._carry_forward_browser_vnc_password(answers, tmp_path)
        password = answers.browser_vnc_password
        # VNC authentication reads eight characters and no more.
        assert re.fullmatch(r"[A-Za-z0-9]{8}", password), password
        module = _load_pool(monkeypatch, tmp_path / "shm")
        inst = module.BrowserInstance("alice", "/unused", ":100", 9300, 5900, 0)
        module._write_vnc_password_file(inst, password)

        (tmp_path / self.NAME).write_text("Kept1234\n")
        setup_wizard._carry_forward_browser_vnc_password(answers, tmp_path)
        assert answers.browser_vnc_password == "Kept1234"
        assert setup_wizard.container_secret_values(answers)[self.NAME] == "Kept1234"

    def test_the_entrypoint_hands_the_file_to_x11vnc_unless_the_operator_set_one(self):
        text = ENTRYPOINT.read_text()
        assert f"/run/secrets/{self.NAME}" in text
        block = text[text.index(f"/run/secrets/{self.NAME}"):text.index("exec tini")]
        assert 'if [ -z "${VNC_PASSWORD:-}" ]' in block
        assert "export VNC_PASSWORD" in block
        # Exported where the API token is, after websockify and the proxy started.
        assert text.index("export VNC_PASSWORD") > text.index("websockify --web")
        assert text.index("export VNC_PASSWORD") > text.index("egress_proxy.py")


class TestTheseAssertionsCanFail:
    """Each check above asserts over template text, and reading one tells you
    little about whether it can go red."""

    @pytest.mark.parametrize(
        "source, mutate, why",
        [
            ("docker-full",
             lambda t: t.replace("${BROWSER_VNC_BIND:-127.0.0.1}", "0.0.0.0"),
             "the Docker stack back to every interface"),
            ("docker-full",
             lambda t: t.replace("${BROWSER_VNC_BIND:-127.0.0.1}",
                                 "${BROWSER_VNC_BIND:-0.0.0.0}"),
             "a variable whose default is still wide open"),
        ],
        ids=["docker_all_interfaces", "docker_default_wide_open"],
    )
    def test_a_broken_compose_is_rejected(self, monkeypatch, tmp_path, source,
                                          mutate, why):
        """Feed the mutation to the *production* checks rather than to a copy of
        their logic.

        The first cut of this control re-implemented the assertions inline,
        which meant it proved the mutation anchors were live and nothing about
        whether the real checks work — weaken one of them and the control stays
        green. Writing the mutated text to a file and repointing
        `COMPOSE_SOURCES` is what makes it exercise the same code path a
        regression would.
        """
        original = COMPOSE_SOURCES[source]
        broken_text = mutate(original.read_text())
        assert broken_text != original.read_text(), (
            f"the mutation changed nothing — anchor stale ({why})"
        )
        broken = tmp_path / original.name
        broken.write_text(broken_text)
        monkeypatch.setitem(COMPOSE_SOURCES, source, broken)

        checks = TestTheConsoleIsNotPublishedOnEveryInterface()
        with pytest.raises(AssertionError):
            checks.test_no_browser_port_publishes_on_all_interfaces(source)
            checks.test_every_source_defaults_the_console_to_loopback(source)

    def test_a_loopback_default_check_rejects_a_wildcard(self):
        assert not _is_loopback("0.0.0.0")
        assert not _is_loopback("10.0.0.5")
        assert _is_loopback("127.0.0.1")
