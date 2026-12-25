"""The `host/` units for devbox egress and the browser watchdog, before a VM.

Stage 7's vm tier is what runs them on a real Debian VM (row 10 for the egress
rules). Until then these are files, and this holds the properties a reader
cannot check by eye: the egress script asks for the role's rules, at the front
of the chain, against the subnet the compose renderer gives the devbox network;
and the watchdog restarts only after its debounce. Both scripts are executed
against stub `iptables` and `docker` binaries on PATH.
"""

from __future__ import annotations

import configparser
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

from istota.config import DevboxConfig
from istota.sandbox.vpn_route import VPN_PROXY
from istota.lib.rclone_conf import render_webdav_remote
from tests.support import rotation
from tests.support.host_stubs import install_flock, install_nft_stub, write_stub

REPO = Path(__file__).resolve().parent.parent
HOST = REPO / "host"
EGRESS_SH = HOST / "istota-devbox-egress.sh"
EGRESS_UNIT = HOST / "istota-devbox-egress.service"
WATCHDOG_SH = HOST / "istota-browser-watchdog.sh"
HOLD_SH = HOST / "istota-egress-hold.sh"
HOLD_UNIT = HOST / "istota-egress-hold.service"
WATCHDOG_UNIT = HOST / "istota-browser-watchdog.service"
WATCHDOG_TIMER = HOST / "istota-browser-watchdog.timer"

WANTED = {
    "169.254.0.0/16", "168.63.129.16/32", "10.0.0.0/8", "172.16.0.0/12",
    "192.168.0.0/16", "100.64.0.0/10",
}


def _unit(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read_string(path.read_text())
    return parser


def _stub(bindir: Path, name: str, body: str) -> None:
    path = bindir / name
    write_stub(path, "#!/bin/sh\n" + body)


@pytest.mark.parametrize("script", [EGRESS_SH, WATCHDOG_SH, HOLD_SH])
def test_the_scripts_parse_and_are_executable(script):
    assert os.access(script, os.X_OK), f"{script.name} is not executable"
    result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "set -euo pipefail" in script.read_text()


class TestTheEgressRules:
    def _run(self, tmp_path: Path, env: dict | None = None) -> list[list[str]]:
        bindir = tmp_path / "bin"
        bindir.mkdir()
        calls = tmp_path / "calls"
        # `-C` answers "absent", so each rule is inserted once.
        _stub(bindir, "iptables",
              f'echo "$@" >> {calls}\ncase " $* " in *" -C "*) exit 1 ;; esac\nexit 0\n')
        run_env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}")
        run_env.pop("ISTOTA_DEVBOX_SUBNET", None)
        run_env.update(env or {})
        result = subprocess.run(["bash", str(EGRESS_SH)], capture_output=True,
                                text=True, env=run_env, timeout=30)
        assert result.returncode == 0, result.stderr
        return [line.split() for line in calls.read_text().splitlines()]

    def _devbox_inserts(self, tmp_path: Path, env: dict | None = None) -> list[list[str]]:
        return [c for c in self._run(tmp_path, env) if "-I" in c and "istota-devbox:" in c]

    def test_every_destination_is_dropped_from_the_default_subnet(self, tmp_path):
        inserts = self._devbox_inserts(tmp_path)
        dests = {c[c.index("-d") + 1] for c in inserts}
        sources = {c[c.index("-s") + 1] for c in inserts}
        assert dests == WANTED
        assert sources == {DevboxConfig().network_subnet}
        assert all(c[-2:] == ["-j", "DROP"] for c in inserts)

    def test_the_subnet_comes_from_the_environment(self, tmp_path):
        inserts = self._devbox_inserts(tmp_path, {"ISTOTA_DEVBOX_SUBNET": "172.31.0.0/24"})
        assert {c[c.index("-s") + 1] for c in inserts} == {"172.31.0.0/24"}

    def test_every_rule_goes_to_the_front_and_waits_for_the_lock(self, tmp_path):
        calls = self._run(tmp_path)
        assert calls
        for call in calls:
            assert call[:2] == ["-w", "5"], call
            assert "-A" not in call, call
            if "-I" in call:
                assert call[call.index("-I") + 1:call.index("-I") + 3] in (["DOCKER-USER", "1"], ["INPUT", "1"])

    def test_the_subnet_default_is_the_renderers(self):
        from istota.config import Config, ContainerConfig, DeveloperConfig
        from istota.devbox import compose_file

        config = Config()
        config.developer = DeveloperConfig(
            devbox_proxy_socket_dir="/data/devbox/cred",
            container=ContainerConfig(exec_socket_dir="/data/devbox/exec"),
        )
        config.devbox = DevboxConfig(enabled=True, users=["alice"])
        doc = yaml.safe_load(compose_file.render_devbox_compose(config))
        subnet = doc["networks"]["devbox"]["ipam"]["config"][0]["subnet"]
        assert f'DEVBOX_SUBNET_DEFAULT="{subnet}"' in EGRESS_SH.read_text()

    def test_the_unit_runs_after_docker_once_per_boot(self):
        unit = _unit(EGRESS_UNIT)
        assert "docker.service" in unit["Unit"]["After"]
        assert "docker.service" in unit["Unit"]["Requires"]
        assert unit["Service"]["Type"] == "oneshot"
        assert unit["Service"]["RemainAfterExit"] == "yes"
        assert unit["Service"]["ExecStart"].endswith("istota-devbox-egress")
        assert unit["Service"]["EnvironmentFile"] == "-/srv/app/istota/host.env"
        assert unit["Install"]["WantedBy"] == "multi-user.target"


class TestTheEgressHold:
    """#946: the hold is an nft table of its own, in before dockerd starts the
    containers its restart policy brings back at boot, so the stack cannot reach
    out between a reboot and anyone adding a rule by hand."""

    def _run(self, tmp_path: Path, *args: str, state: str | None, table: bool = False,
             nft: bool = True, **env: str) -> tuple[subprocess.CompletedProcess, Path, Path]:
        stack = tmp_path / "stack"
        stack.mkdir(exist_ok=True)
        hold = stack / ".egress-hold"
        if state is None:
            hold.unlink(missing_ok=True)
        else:
            hold.write_text(state)
        bindir = tmp_path / "bin"
        bindir.mkdir(exist_ok=True)
        if nft:
            install_nft_stub(bindir)
        nft_state = tmp_path / "nft-table"
        if table:
            nft_state.write_text("old\n")
        calls = tmp_path / "nft-calls"
        calls.unlink(missing_ok=True)
        # The stubs and the system's own tools only, so a missing nft is missing.
        run_env = {"PATH": f"{bindir}:/usr/bin:/bin", "ISTOTA_STACK_DIR": str(stack),
                   "ISTOTA_MOUNT_DIR": str(tmp_path / "mount"),
                   "NFT_STATE": str(nft_state), "NFT_CALLS": str(calls), **env}
        result = subprocess.run(["bash", str(HOLD_SH), *args], capture_output=True, text=True,
                                env=run_env, timeout=30)
        return result, nft_state, calls

    @staticmethod
    def _calls(calls: Path) -> list[str]:
        return calls.read_text().splitlines() if calls.exists() else []

    def test_a_held_stack_gets_the_table_in_one_transaction(self, tmp_path):
        result, table, calls = self._run(tmp_path, state="1\n")
        assert result.returncode == 0, result.stderr
        assert self._calls(calls) == ["-f -"]
        rules = table.read_text()
        lines = [line.strip() for line in rules.splitlines() if line.strip()]
        # Declared, deleted and written again in one `nft -f`: no gap on a re-run.
        assert lines[:3] == ["table inet istota_egress_hold", "delete table inet istota_egress_hold",
                             "table inet istota_egress_hold {"]
        assert "type filter hook forward priority filter - 10; policy accept;" in lines
        drops = [line for line in lines if " drop" in line]
        assert len(drops) == 2, rules
        for line in drops:
            assert line.startswith('iifname "br-*" oifname != "br-*" '), line
        assert any(" ct direction original " in line for line in drops)
        assert any(" ct state invalid,untracked " in line for line in drops)

    def test_a_re_run_replaces_the_table_rather_than_deleting_it_first(self, tmp_path):
        result, table, calls = self._run(tmp_path, state="1\n", table=True)
        assert result.returncode == 0, result.stderr
        assert self._calls(calls) == ["-f -"]
        assert "hook forward" in table.read_text()

    @pytest.mark.parametrize("state", ["", "0\n", " \n"])
    def test_empty_or_0_is_not_held_and_lifts_a_table_left_in(self, tmp_path, state):
        result, table, calls = self._run(tmp_path, state=state, table=True)
        assert result.returncode == 0, result.stderr
        assert not table.exists()
        assert "delete table inet istota_egress_hold" in self._calls(calls)

    def test_no_state_file_and_no_table_writes_nothing(self, tmp_path):
        result, _, calls = self._run(tmp_path, state=None)
        assert result.returncode == 0, result.stderr
        assert self._calls(calls) == ["list table inet istota_egress_hold"]

    def test_not_held_needs_no_nft(self, tmp_path):
        """docker.service requires the unit: an install that is not held must
        never fail it."""
        result, _, _ = self._run(tmp_path, state=None, nft=False)
        assert result.returncode == 0, result.stderr

    def test_held_without_nft_fails(self, tmp_path):
        result, _, _ = self._run(tmp_path, state="1\n", nft=False)
        assert result.returncode == 1
        assert "no nft" in result.stderr

    def test_a_refused_table_fails(self, tmp_path):
        result, table, _ = self._run(tmp_path, state="1\n", NFT_REFUSE="1")
        assert result.returncode == 1
        assert not table.exists()

    def test_held_and_present_answer_by_exit_status(self, tmp_path):
        assert self._run(tmp_path, "held", state="1\n")[0].returncode == 0
        assert self._run(tmp_path, "held", state="0\n")[0].returncode == 1
        assert self._run(tmp_path, "held", state=None)[0].returncode == 1
        assert self._run(tmp_path, "present", state=None, table=True)[0].returncode == 0
        (tmp_path / "nft-table").unlink()
        assert self._run(tmp_path, "present", state=None)[0].returncode == 1

    def test_the_unit_is_in_before_dockerd_and_required_by_it(self):
        unit = _unit(HOLD_UNIT)
        assert "docker.service" in unit["Unit"]["Before"].split()
        assert "nftables.service" in unit["Unit"]["After"].split()
        assert unit["Unit"]["RequiresMountsFor"] == "/srv/app/istota"
        assert unit["Unit"]["DefaultDependencies"] == "no"
        assert unit["Install"]["RequiredBy"] == "docker.service"
        assert unit["Service"]["Type"] == "oneshot"
        assert unit["Service"]["RemainAfterExit"] == "yes"
        assert unit["Service"]["ExecStart"] == "/usr/local/sbin/istota-egress-hold apply"

    def test_provision_runs_the_script_and_never_restarts_the_unit(self):
        """Restarting a unit docker.service requires restarts dockerd."""
        text = PROVISION.read_text()
        assert " nftables " in re.search(r"^apt_install ca-certificates .*$", text, re.M).group(0)
        assert 'install -m 0755 "${HERE}/istota-egress-hold.sh" /usr/local/sbin/istota-egress-hold' in text
        assert "systemctl enable istota-egress-hold.service" in text
        assert not re.search(r"systemctl (re|try-re|reload-or-re)start[^\n]*istota-egress-hold", text)
        # Before the egress unit's restart, so a held stack is held throughout.
        assert text.index("/usr/local/sbin/istota-egress-hold apply") \
            < text.index("systemctl restart istota-devbox-egress.service")

    def test_only_istota_stack_writes_the_state_file(self):
        """Not host.env, which the management role writes key by key and the
        backups copy: the role, provision.sh and the Mac CLI never name it."""
        paths = [PROVISION, HOST / "mac" / "istota-stack", *sorted((REPO / "ansible").rglob("*"))]
        for path in paths:
            if path.is_file():
                assert ".egress-hold" not in path.read_text(errors="replace"), path

    def test_the_stack_unit_says_it_is_the_unit(self):
        stack = _unit(HOST / "istota-stack.service")
        assert stack["Service"]["Environment"] == "ISTOTA_STACK_UNIT=1"


def _browser_actions(calls: str) -> list[str]:
    """The compose calls that restart or start the browser; the paths in a
    call can hold the word "restart" through the test's own name."""
    return [line for line in calls.splitlines()
            if line.endswith(("--profile browser restart browser", "--profile browser up -d browser"))]


class TestTheBrowserWatchdog:
    def _run(self, tmp_path: Path, statuses: list[str], *, stack_active: bool = True,
             daemon_running: bool = True, daily_hour: str = "99") -> str:
        bindir = tmp_path / "bin"
        bindir.mkdir()
        calls = tmp_path / "docker-calls"
        status = tmp_path / "status"
        # `compose ps -q daemon` prints the running daemon's id, or nothing.
        daemon = tmp_path / "daemon-ps"
        daemon.write_text("0123456789ab\n" if daemon_running else "")
        _stub(bindir, "docker",
              f'echo "$@" >> {calls}\n'
              f'if [ "$1" = inspect ]; then cat {status}; fi\n'
              f'case " $* " in *" ps -q daemon "*) cat {daemon} ;; esac\nexit 0\n')
        _stub(bindir, "curl", "exit 0\n")
        _stub(bindir, "systemctl", f"exit {0 if stack_active else 3}\n")
        stack = tmp_path / "stack"
        stack.mkdir()
        env = dict(
            os.environ,
            PATH=f"{bindir}:{os.environ['PATH']}",
            ISTOTA_STACK_DIR=str(stack),
            ISTOTA_MOUNT_DIR=str(tmp_path / "mount"),
            ISTOTA_STACK_BIN=str(HOST / "istota-stack"),
            ISTOTA_BROWSER_WATCHDOG_STATE_DIR=str(tmp_path / "state"),
            ISTOTA_BROWSER_WATCHDOG_LOG=str(tmp_path / "log" / "health.log"),
            # Never due inside the test, whatever the clock says.
            ISTOTA_BROWSER_DAILY_RESTART_HOUR=daily_hour,
        )
        for value in statuses:
            status.write_text(value + "\n")
            result = subprocess.run(["bash", str(WATCHDOG_SH), "check"],
                                    capture_output=True, text=True, env=env, timeout=30)
            assert result.returncode == 0, result.stderr
        return calls.read_text() if calls.exists() else ""

    def test_a_healthy_container_is_left_alone(self, tmp_path):
        assert "restart" not in self._run(tmp_path, ["healthy", "healthy", "healthy"])

    def test_one_unhealthy_read_is_not_enough(self, tmp_path):
        assert "restart" not in self._run(tmp_path, ["unhealthy"])

    def test_two_in_a_row_restart_it_through_compose(self, tmp_path):
        calls = self._run(tmp_path, ["unhealthy", "unhealthy"])
        restart = [line for line in calls.splitlines() if line.endswith("--profile browser restart browser")]
        assert restart and restart[0].startswith("compose --project-name istota"), calls

    def test_a_healthy_read_resets_the_debounce(self, tmp_path):
        assert "restart" not in self._run(tmp_path, ["unhealthy", "healthy", "unhealthy"])

    def test_a_stack_that_is_not_running_is_left_alone(self, tmp_path):
        """Before the first start (an in-place migration provisions beside the
        old install) and after an operator stops it, there is nothing to watch:
        a restart would bring up a browser nobody asked for."""
        calls = self._run(tmp_path, ["missing", "missing", "missing"], stack_active=False)
        assert "restart" not in calls and " up " not in calls, calls

    def test_a_stack_brought_down_leaves_the_browser_down(self, tmp_path):
        """ISSUE-1200: `istota-stack down` leaves istota-stack.service active,
        and the watchdog read the removed browser as unhealthy, alerted and
        started it again two minutes later."""
        calls = self._run(tmp_path, ["missing", "missing", "missing"], daemon_running=False)
        assert _browser_actions(calls) == [], calls
        log = tmp_path / "log" / "health.log"
        assert "ALERT" not in (log.read_text() if log.exists() else "")

    def test_a_stopped_stack_is_left_alone_whatever_the_browser_last_read(self, tmp_path):
        """A `compose stop` keeps the container, and its last health status,
        with the unit still active: only the daemon gate stops a restart."""
        calls = self._run(tmp_path, ["unhealthy", "unhealthy", "unhealthy"], daemon_running=False)
        assert _browser_actions(calls) == [], calls
        log = tmp_path / "log" / "health.log"
        assert "ALERT" not in (log.read_text() if log.exists() else "")

    def test_the_daily_restart_waits_for_the_daemon(self, tmp_path):
        calls = self._run(tmp_path, ["healthy"], daemon_running=False, daily_hour="0")
        assert _browser_actions(calls) == [], calls

    def test_a_missing_browser_is_stopped_not_unhealthy(self, tmp_path):
        calls = self._run(tmp_path, ["missing", "missing", "missing"])
        assert _browser_actions(calls) == [], calls
        log = tmp_path / "log" / "health.log"
        assert "ALERT" not in (log.read_text() if log.exists() else "")

    def test_the_daily_restart_does_not_bring_up_a_missing_browser(self, tmp_path):
        calls = self._run(tmp_path, ["missing"], daily_hour="0")
        assert _browser_actions(calls) == [], calls

    def test_the_daily_restart_waits_for_a_running_stack(self, tmp_path):
        calls = self._run(tmp_path, ["healthy"], stack_active=False, daily_hour="0")
        assert "restart" not in calls, calls

    def test_it_watches_the_container_the_compose_file_names(self):
        compose = yaml.safe_load((REPO / "docker" / "docker-compose.yml").read_text())
        name = compose["services"]["browser"]["container_name"]
        assert f"ISTOTA_BROWSER_CONTAINER:-{name}" in WATCHDOG_SH.read_text()

    def test_the_timer_runs_the_check_every_minute(self):
        timer = _unit(WATCHDOG_TIMER)
        assert timer["Timer"]["OnCalendar"] == "*-*-* *:*:00"
        assert timer["Install"]["WantedBy"] == "timers.target"
        service = _unit(WATCHDOG_UNIT)
        assert service["Service"]["Type"] == "oneshot"
        assert service["Service"]["ExecStart"].endswith("istota-browser-watchdog check")


PROVISION = HOST / "provision.sh"
SCRIPTS = [
    PROVISION, HOST / "istota-stack", HOST / "istota-certbot",
]


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_the_stage_6_scripts_parse_and_are_executable(script):
    assert os.access(script, os.X_OK), f"{script.name} is not executable"
    result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "set -euo pipefail" in script.read_text()


def test_the_wrapper_is_posix_sh():
    wrapper = HOST / "istota"
    assert os.access(wrapper, os.X_OK)
    result = subprocess.run(["sh", "-n", str(wrapper)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "exec istota" in wrapper.read_text()


class TestTheProxiedListenerRule:
    """INGRESS=proxied: the published port is reachable from UPSTREAM_PROXY only."""

    def _run(self, tmp_path: Path, env: dict) -> list[list[str]]:
        bindir = tmp_path / "bin"
        bindir.mkdir()
        calls = tmp_path / "calls"
        _stub(bindir, "iptables",
              f'echo "$@" >> {calls}\ncase " $* " in *" -C "*) exit 1 ;; esac\nexit 0\n')
        run_env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", **env)
        result = subprocess.run(["bash", str(EGRESS_SH)], capture_output=True,
                                text=True, env=run_env, timeout=30)
        assert result.returncode == 0, result.stderr
        return [line.split() for line in calls.read_text().splitlines()]

    def _proxied(self, calls):
        return [c for c in calls if "-I" in c and "--ctorigdstport" in c]

    def test_upstreams_return_before_the_drop(self, tmp_path):
        calls = self._run(tmp_path, {
            "INGRESS": "proxied", "LISTEN_ADDR": "10.0.0.5", "LISTEN_PORT": "8080",
            "UPSTREAM_PROXY": "10.0.0.2,10.0.0.3",
        })
        rules = self._proxied(calls)
        # Each is inserted at position 1, so the last inserted is evaluated first:
        # the drop goes in first and both upstreams' RETURNs land ahead of it.
        assert rules[0][-2:] == ["-j", "DROP"] and "-s" not in rules[0]
        returns = rules[1:]
        assert {c[c.index("-s") + 1] for c in returns} == {"10.0.0.2", "10.0.0.3"}
        assert all(c[-2:] == ["-j", "RETURN"] for c in returns)
        for rule in rules:
            assert rule[rule.index("--ctorigdst") + 1] == "10.0.0.5"
            assert rule[rule.index("--ctorigdstport") + 1] == "8080"

    def test_no_rule_outside_proxied_mode(self, tmp_path):
        assert self._proxied(self._run(tmp_path, {"INGRESS": "direct"})) == []

    def test_proxied_without_an_upstream_fails(self, tmp_path):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _stub(bindir, "iptables", "exit 1\n")
        result = subprocess.run(
            ["bash", str(EGRESS_SH)], capture_output=True, text=True, timeout=30,
            env=dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}",
                     INGRESS="proxied", LISTEN_ADDR="10.0.0.5", UPSTREAM_PROXY=""),
        )
        assert result.returncode != 0


# A stateful `iptables` for DOCKER-USER and INPUT: `-C`, `-I`, `-A`, `-D` and `-S`
# against a JSON list per chain, so a second run meets the first run's rules the way
# the unit meets the chain on a re-run, and the comment-keyed removal is exercised.
# Perl because the scripts call it a thousand times a run and it starts in a
# third of Python's time; it writes the JSON the tests read. A rule is a list
# of strings, so the few lines of JSON here are all there is to know.
STATEFUL_IPTABLES = r'''#!/usr/bin/perl
use strict;
sub quoted { my $t = shift; $t =~ s/(["\\])/\\$1/g; return "\"$t\"" }
sub listed { return "[" . join(", ", map { quoted($_) } @_) . "]" }
my @args = @ARGV;
open(my $log, ">>", $ENV{IPT_CALLS}) or die; print $log listed(@args), "\n"; close $log;
splice(@args, 0, 2) if @args >= 2 && $args[0] eq "-w" && $args[1] eq "5";
my ($op, $chain, @rest) = @args;
exit 2 unless $chain eq "DOCKER-USER" || $chain eq "INPUT";
my $path = $ENV{IPT_STATE} . ($chain eq "INPUT" ? ".INPUT" : "");
my $text = $chain eq "INPUT" ? "[]" : '[["-j", "RETURN"]]';
if (open(my $fh, "<", $path)) { local $/; $text = <$fh>; close $fh }
my $string = qr/"(?:[^"\\]|\\.)*"/;
my @rules;
while ($text =~ /\[($string(?:, $string)*)\]/g) {
  my @words = $1 =~ /$string/g;
  s/^"|"$//g, s/\\(.)/$1/g for @words;
  push @rules, [@words];
}
my $rest = listed(@rest);
my ($found) = grep { listed(@{$rules[$_]}) eq $rest } 0 .. $#rules;
if ($op eq "-S") {
  print $chain eq "DOCKER-USER" ? "-N DOCKER-USER\n" : "-P INPUT ACCEPT\n";
  for my $rule (@rules) {
    # iptables lists an apostrophe as \', so a comment holding one is never found again.
    print "-A $chain ", join(" ", map { (my $t = $_) =~ s/'/\\'/g; / / ? "\"$t\"" : $_ } @$rule), "\n";
  }
  exit 0;
}
if ($op eq "-C") { exit(defined $found ? 0 : 1) }
if ($op eq "-D") { exit 1 unless defined $found; splice(@rules, $found, 1) }
elsif ($op eq "-I") {
  my $position = @rest && $rest[0] =~ /^\d+$/ ? shift @rest : 1;
  splice(@rules, $position - 1, 0, [@rest]);
}
elsif ($op eq "-A") { push @rules, [@rest] }
else { exit 2 }
open(my $fh, ">", $path) or die; print $fh "[", join(", ", map { listed(@$_) } @rules), "]"; close $fh;
'''

LOOPBACK_COMMENT_PREFIX = "istota-host-loopback:"
GATEWAY = "192.168.5.2"
#: A compose network's container, and one on the devbox network's default subnet.
CONTAINER = "172.18.0.5"
DEVBOX = "172.30.0.5"


def _first_verdict(chain: list[list[str]], src: str, dst: str, proto: str, dport: int,
                   iface: tuple[str, str] = ("br-0a1b2c3d4e5f", "eth0")) -> str | None:
    """The target of the first DOCKER-USER rule a new packet matches, as iptables
    walks the chain. Only the matches these scripts write are modelled; any other
    token fails the test rather than being skipped. `iface` is the way in and out:
    by default out of a compose bridge to the world."""
    import fnmatch
    import ipaddress

    for rule in chain:
        if "--ctorigdst" in rule or "--ctstate" in rule or "--ctdir" in rule:
            continue
        matched = True
        negate = False
        i = 0
        while i < len(rule) and rule[i] != "-j":
            token = rule[i]
            if token == "!":
                negate = True
                i += 1
                continue
            if token in ("-s", "-d"):
                net = ipaddress.ip_network(rule[i + 1], strict=False)
                addr = ipaddress.ip_address(src if token == "-s" else dst)
                hit = addr in net
            elif token in ("-i", "-o"):
                hit = fnmatch.fnmatchcase(iface[token == "-o"], rule[i + 1].replace("+", "*"))
            elif token == "-p":
                hit = rule[i + 1] == proto
            elif token == "--dport":
                hit = int(rule[i + 1]) == dport
            elif token in ("-m", "--comment"):
                i += 2
                continue
            else:
                raise AssertionError(f"unmodelled token {token!r} in {rule}")
            if hit == negate:
                matched = False
            negate = False
            i += 2
        if matched:
            return rule[rule.index("-j") + 1]
    return None


BROWSER = "172.29.0.2"
#: gluetun's address on the same network, with the VPN on.
VPN = "172.29.0.3"
#: The daemon's address on the same network, which also holds its default route.
BROWSER_NETWORK_PEER = "172.29.0.129"
#: The tunnel network's bridge, as docker/docker-compose.tunnel.yml names it.
TUNNEL_BRIDGE = "br-istota-tun"
BROWSER_COMMENT_PREFIX = "istota-browser:"
BROWSER_GRANT_PREFIX = "istota-browser-grant:"
BROWSER_GRANT_COMMENT = "istota-browser-grant: an address of a name in [browser] private_hosts"


class TestTheVmsOwnAddresses:
    """#903: traffic to an address the VM holds goes through INPUT, which DOCKER-USER
    never sees. `tests/vm/test_browser.py::TestTheVmsOwnAddresses` is the witness on a
    real kernel; this holds the rule's shape and its convergence."""

    @pytest.fixture
    def rig(self):
        return TestTheHostLoopbackBlock()

    def _input(self, tmp_path: Path) -> list[list[str]]:
        import json

        path = tmp_path / "chain.json.INPUT"
        rules = json.loads(path.read_text()) if path.exists() else []
        # The tunnel's own rule names its interface: TestTheTunnelFirewall.
        return [r for r in rules if TUNNEL_BRIDGE not in r]

    def test_the_browser_the_vpn_and_the_devbox_subnet_are_dropped_and_nothing_else(self, rig, tmp_path):
        rig._run(tmp_path, {})
        rules = self._input(tmp_path)
        assert sorted(r[r.index("-s") + 1] for r in rules) == sorted([BROWSER, VPN, DevboxConfig().network_subnet])

    def test_only_what_they_open_is_dropped_on_every_address_and_protocol(self, rig, tmp_path):
        rig._run(tmp_path, {})
        for rule in self._input(tmp_path):
            assert rule[-2:] == ["-j", "DROP"]
            assert rule[rule.index("--ctstate") - 1:rule.index("--ctstate") + 2] == [
                "!", "--ctstate", "ESTABLISHED,RELATED"]
            assert "-d" not in rule and "-p" not in rule

    def test_only_a_compose_bridge_matches(self, rig, tmp_path):
        """With no devbox nothing here holds its subnet, and a real host in that range
        reaches the VM over eth0: dropping it could cut off the operator's SSH."""
        rig._run(tmp_path, {})
        assert {r[r.index("-i") + 1] for r in self._input(tmp_path)} == {"br-+"}

    @pytest.mark.parametrize("subnet", ["not-a-subnet", "172.30.0.0", "172.30.0.256/24", "172.30.0.0/33"])
    def test_a_bad_devbox_subnet_fails_the_unit_after_every_rule_is_applied(self, rig, tmp_path, subnet):
        result = rig._run(tmp_path, {"ISTOTA_DEVBOX_SUBNET": subnet}, ok=False)
        assert result.returncode == 1
        assert "ISTOTA_DEVBOX_SUBNET" in result.stderr
        assert sorted(r[r.index("-s") + 1] for r in self._input(tmp_path)) == sorted(
            [BROWSER, VPN, DevboxConfig().network_subnet])
        assert rig._verdict(tmp_path, BROWSER, "tcp", 80, dst="10.0.0.1") == "DROP"
        assert rig._verdict(tmp_path, DEVBOX, "tcp", 80, dst="10.0.0.1") == "DROP"

    def test_a_rerun_leaves_one_copy_of_each(self, rig, tmp_path):
        rig._run(tmp_path, {})
        first = self._input(tmp_path)
        rig._run(tmp_path, {})
        assert self._input(tmp_path) == first

    def test_a_changed_address_leaves_no_old_rule(self, rig, tmp_path):
        rig._run(tmp_path, {})
        rig._run(tmp_path, {"ISTOTA_BROWSER_SUBNET": "172.28.0.0/24", "ISTOTA_DEVBOX_SUBNET": "172.31.0.0/24"})
        assert sorted(r[r.index("-s") + 1] for r in self._input(tmp_path)) == [
            "172.28.0.2", "172.28.0.3", "172.31.0.0/24"]

    def test_a_browser_grant_does_not_open_it(self, rig, tmp_path):
        stack = TestTheBrowserFirewall()._stack_bin(tmp_path, "10.0.0.5\n")
        rig._run(tmp_path, {"ISTOTA_STACK_BIN": stack})
        assert [r for r in self._input(tmp_path) if r[r.index("-j") + 1] != "DROP"] == []

    def test_a_grant_refresh_writes_nothing_here(self, rig, tmp_path):
        """It runs on a timer, and a rewrite here would open a gap each tick."""
        import json

        stack = TestTheBrowserFirewall()._stack_bin(tmp_path, "10.0.0.5\n")
        rig._run(tmp_path, {"ISTOTA_STACK_BIN": stack})
        (tmp_path / "calls").write_text("")
        rig._run(tmp_path, {"ISTOTA_STACK_BIN": stack}, args=["--browser-grants"])
        assert [c for c in map(json.loads, (tmp_path / "calls").read_text().splitlines()) if "INPUT" in c] == []


class TestTheBrowserFirewall:
    """The rules outside Chrome (#884): the egress proxy depends on Chrome honouring
    its flags, and a compromised renderer can open its own sockets. Scoped to the
    browser's one address, since the daemon's traffic leaves through this network."""

    @pytest.fixture
    def rig(self):
        return TestTheHostLoopbackBlock()

    def _browser_rules(self, rig, tmp_path: Path) -> list[list[str]]:
        return [r for r in rig._chain(tmp_path)
                if any(t.startswith(BROWSER_COMMENT_PREFIX) for t in r)]

    @pytest.mark.parametrize("dest", [
        "169.254.169.254", "168.63.129.16", "10.0.0.1", "172.18.0.3", "192.168.1.1", "100.64.0.1",
    ])
    def test_the_browser_reaches_no_private_range(self, rig, tmp_path, dest):
        rig._run(tmp_path, {})
        assert rig._verdict(tmp_path, BROWSER, "tcp", 80, dst=dest) == "DROP"

    def test_it_drops_what_a_devbox_drops(self, rig, tmp_path):
        rig._run(tmp_path, {})
        drops = {r[r.index("-d") + 1] for r in self._browser_rules(rig, tmp_path) if "DROP" in r}
        assert drops == WANTED

    def test_the_browser_still_reaches_the_internet(self, rig, tmp_path):
        rig._run(tmp_path, {})
        assert rig._verdict(tmp_path, BROWSER, "tcp", 443, dst="1.1.1.1") != "DROP"

    def test_the_daemon_on_the_same_network_is_not_filtered(self, rig, tmp_path):
        rig._run(tmp_path, {})
        assert rig._verdict(tmp_path, BROWSER_NETWORK_PEER, "tcp", 443, dst="10.0.0.1") != "DROP"
        assert rig._verdict(tmp_path, BROWSER_NETWORK_PEER, "tcp", 9223, dst=BROWSER) != "DROP"

    def test_replies_pass_before_any_drop(self, rig, tmp_path):
        """DOCKER-USER runs ahead of Docker's own conntrack accept, so without this
        the API's answers to the daemon and a published port's are dropped."""
        rig._run(tmp_path, {})
        rules = self._browser_rules(rig, tmp_path)
        first = rules[0]
        assert first[first.index("-s") + 1] == BROWSER
        assert first[first.index("--ctstate") + 1] == "ESTABLISHED,RELATED"
        assert first[first.index("-j") + 1] == "RETURN"
        assert all(r[r.index("-s") + 1] == BROWSER for r in rules)
        chain = rig._chain(tmp_path)
        assert chain.index(first) < min(chain.index(r) for r in rules if r[r.index("-j") + 1] == "DROP")

    def test_the_host_loopback_returns_do_not_let_it_through(self, rig, tmp_path):
        """A RETURN leaves the chain, so these must land in front of that block's."""
        rig._run(tmp_path, {"HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": GATEWAY,
                            "HOST_LOOPBACK_ALLOW": "11434"})
        assert rig._verdict(tmp_path, BROWSER, "tcp", 11434) == "DROP"
        assert rig._verdict(tmp_path, BROWSER, "udp", 53) == "DROP"
        assert rig._verdict(tmp_path, CONTAINER, "tcp", 11434) == "RETURN"

    def _stack_bin(self, tmp_path: Path, answer: str, rc: int = 0) -> str:
        """Stands in for `istota-stack browser-grant-addresses`, reading the answer
        from a file so that a test can change it between runs."""
        answer_file = tmp_path / "grant-answer"
        answer_file.write_text(answer)
        stub = tmp_path / "stack-stub"
        write_stub(stub, f'#!/bin/bash\n[ "$1" = browser-grant-addresses ] || exit 64\ncat {answer_file}\nexit {rc}\n')
        return str(stub)

    def _grants(self, rig, tmp_path: Path) -> list[list[str]]:
        return [r for r in rig._chain(tmp_path) if any(t.startswith(BROWSER_GRANT_PREFIX) for t in r)]

    def test_the_grant_rules_keep_the_comment_open_rules_already_carry(self, rig, tmp_path):
        """The comment is how the script finds its own rules. A new value would leave
        every open rule behind on an upgrade, and a RETURN above the DROPs for good."""
        rig._run(tmp_path, {"ISTOTA_STACK_BIN": self._stack_bin(tmp_path, "10.0.0.5\n")})
        grants = self._grants(rig, tmp_path)
        assert len(grants) == 1
        assert BROWSER_GRANT_COMMENT in grants[0]

    def test_a_granted_name_opens_its_addresses_only(self, rig, tmp_path):
        rig._run(tmp_path, {"ISTOTA_STACK_BIN": self._stack_bin(tmp_path, "10.0.0.5\n192.168.8.7\n")})
        assert rig._verdict(tmp_path, BROWSER, "tcp", 443, dst="10.0.0.5") == "RETURN"
        assert rig._verdict(tmp_path, BROWSER, "tcp", 443, dst="192.168.8.7") == "RETURN"
        assert rig._verdict(tmp_path, BROWSER, "tcp", 443, dst="10.0.0.6") == "DROP"
        assert rig._verdict(tmp_path, BROWSER, "tcp", 443, dst="192.168.8.8") == "DROP"
        assert rig._verdict(tmp_path, BROWSER_NETWORK_PEER, "tcp", 443, dst="10.0.0.6") != "DROP"

    def test_no_second_setting_is_read(self, rig, tmp_path):
        rig._run(tmp_path, {"ISTOTA_BROWSER_EGRESS_ALLOW": "10.0.0.5"})
        assert rig._verdict(tmp_path, BROWSER, "tcp", 443, dst="10.0.0.5") == "DROP"

    def test_a_refresh_follows_a_changed_address(self, rig, tmp_path):
        env = {"ISTOTA_STACK_BIN": self._stack_bin(tmp_path, "10.0.0.5\n")}
        rig._run(tmp_path, env)
        (tmp_path / "grant-answer").write_text("10.0.0.9\n")
        rig._run(tmp_path, env, args=["--browser-grants"])
        assert rig._verdict(tmp_path, BROWSER, "tcp", 443, dst="10.0.0.9") == "RETURN"
        assert rig._verdict(tmp_path, BROWSER, "tcp", 443, dst="10.0.0.5") == "DROP"

    def test_a_refresh_adds_before_it_removes_and_touches_only_the_grants(self, rig, tmp_path):
        """The whole script deletes and re-inserts every rule, which on a timer would
        open a gap each tick."""
        import json

        env = {"ISTOTA_STACK_BIN": self._stack_bin(tmp_path, "10.0.0.5\n"), "HOST_LOOPBACK_BLOCK": "1",
               "HOST_GATEWAY_ADDR": GATEWAY}
        rig._run(tmp_path, env)
        (tmp_path / "calls").write_text("")
        (tmp_path / "grant-answer").write_text("10.0.0.9\n")
        rig._run(tmp_path, env, args=["--browser-grants"])
        writes = [c for c in map(json.loads, (tmp_path / "calls").read_text().splitlines())
                  if c[2] in ("-I", "-D", "-A")]
        assert [c[2] for c in writes] == ["-I", "-D"]
        assert all(any(t.startswith(BROWSER_GRANT_PREFIX) for t in c) for c in writes)

    def test_an_unchanged_refresh_writes_nothing(self, rig, tmp_path):
        import json

        env = {"ISTOTA_STACK_BIN": self._stack_bin(tmp_path, "10.0.0.5\n")}
        rig._run(tmp_path, env)
        first = rig._chain(tmp_path)
        (tmp_path / "calls").write_text("")
        rig._run(tmp_path, env, args=["--browser-grants"])
        assert rig._chain(tmp_path) == first
        calls = list(map(json.loads, (tmp_path / "calls").read_text().splitlines()))
        assert not [c for c in calls if c[2] in ("-I", "-D", "-A")]

    def test_a_name_that_stops_resolving_closes_its_grant(self, rig, tmp_path):
        env = {"ISTOTA_STACK_BIN": self._stack_bin(tmp_path, "10.0.0.5\n")}
        rig._run(tmp_path, env)
        (tmp_path / "grant-answer").write_text("")
        rig._run(tmp_path, env, args=["--browser-grants"])
        assert self._grants(rig, tmp_path) == []
        assert rig._verdict(tmp_path, BROWSER, "tcp", 443, dst="10.0.0.5") == "DROP"

    def test_a_failed_lookup_grants_nothing_and_the_rest_still_applies(self, rig, tmp_path):
        env = {"ISTOTA_STACK_BIN": self._stack_bin(tmp_path, "10.0.0.5\n", rc=1)}
        rig._run(tmp_path, env)
        assert self._grants(rig, tmp_path) == []
        assert rig._verdict(tmp_path, BROWSER, "tcp", 80, dst="10.0.0.5") == "DROP"

    @pytest.mark.parametrize("junk", ["wiki.example.internal", "10.0.0.256", "0.0.0.0/0", "-j ACCEPT", "10.0.0.5;id"])
    def test_an_answer_that_is_not_an_address_opens_nothing(self, rig, tmp_path, junk):
        rig._run(tmp_path, {"ISTOTA_STACK_BIN": self._stack_bin(tmp_path, junk + "\n")})
        assert self._grants(rig, tmp_path) == []

    def test_the_gateway_is_never_opened_even_if_the_lookup_names_it(self, rig, tmp_path):
        """#953: istota-stack leaves it out; this holds if an answer carries it anyway,
        since a grant names no port and would open every port on the Mac's loopback."""
        env = {"ISTOTA_STACK_BIN": self._stack_bin(tmp_path, f"{GATEWAY}\n10.0.0.5\n"),
               "HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": GATEWAY, "HOST_LOOPBACK_ALLOW": "11434"}
        result = rig._run(tmp_path, env)
        assert [g[g.index("-d") + 1] for g in self._grants(rig, tmp_path)] == ["10.0.0.5/32"]
        assert rig._verdict(tmp_path, BROWSER, "tcp", 5432) == "DROP"
        assert rig._verdict(tmp_path, BROWSER, "tcp", 11434) == "DROP"
        assert rig._verdict(tmp_path, BROWSER, "tcp", 443, dst="10.0.0.5") == "RETURN"
        assert "host gateway" in result.stderr
        rig._run(tmp_path, env, args=["--browser-grants"])
        assert [g[g.index("-d") + 1] for g in self._grants(rig, tmp_path)] == ["10.0.0.5/32"]

    def test_the_gateway_is_matched_whatever_its_spelling(self, rig, tmp_path):
        """is_ipv4 takes leading zeros, so the block is written for 192.168.005.2,
        and a string compare would let 192.168.5.2 through."""
        env = {"ISTOTA_STACK_BIN": self._stack_bin(tmp_path, "192.168.5.2\n"),
               "HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": "192.168.005.2"}
        rig._run(tmp_path, env)
        assert self._grants(rig, tmp_path) == []
        assert rig._verdict(tmp_path, BROWSER, "tcp", 5432) == "DROP"

    def test_a_full_run_keeps_grants_in_front_of_the_drops_and_converges(self, rig, tmp_path):
        env = {"ISTOTA_STACK_BIN": self._stack_bin(tmp_path, "10.0.0.5\n")}
        rig._run(tmp_path, env)
        first = rig._chain(tmp_path)
        rig._run(tmp_path, env)
        assert rig._chain(tmp_path) == first
        assert rig._verdict(tmp_path, BROWSER, "tcp", 443, dst="10.0.0.5") == "RETURN"

    def test_the_refresh_unit_runs_on_a_timer(self):
        service = _unit(HOST / "istota-browser-grants.service")
        assert service["Service"]["Type"] == "oneshot"
        assert service["Service"]["ExecStart"].endswith("istota-devbox-egress --browser-grants")
        timer = _unit(HOST / "istota-browser-grants.timer")
        assert timer["Timer"]["OnUnitActiveSec"]
        assert timer["Timer"]["OnBootSec"]
        provision = PROVISION.read_text()
        assert "istota-browser-grants.service" in provision and "istota-browser-grants.timer" in provision

    def test_the_subnet_setting_moves_the_address(self, rig, tmp_path):
        rig._run(tmp_path, {"ISTOTA_BROWSER_SUBNET": "10.77.3.0/24"})
        assert rig._verdict(tmp_path, "10.77.3.2", "tcp", 80, dst="192.168.1.1") == "DROP"
        assert rig._verdict(tmp_path, BROWSER, "tcp", 80, dst="192.168.1.1") != "DROP"

    @pytest.mark.parametrize("bad", ["172.29.0.0/16", "172.29.0.1/24", "not-a-subnet", "300.29.0.0/24"])
    def test_a_malformed_subnet_keeps_the_default_and_fails_the_unit(self, rig, tmp_path, bad):
        """istota-stack falls back the same way, so the two name one address."""
        result = rig._run(tmp_path, {"ISTOTA_BROWSER_SUBNET": bad}, ok=False)
        assert result.returncode == 1
        assert rig._verdict(tmp_path, BROWSER, "tcp", 80, dst="10.0.0.1") == "DROP"


class TestTheVpnFirewall:
    """gluetun's proxy connects to its local network when asked, so what keeps code
    that escaped Chrome from using it to reach the daemon is these rules (spec:
    vpn-for-web-reads). `_first_verdict` walks the chain for a packet that opens a
    connection; replies are `test_replies_pass_before_any_drop`'s."""

    LOCAL_VM = {"HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": GATEWAY, "HOST_LOOPBACK_ALLOW": "11434"}

    @pytest.fixture
    def rig(self):
        return TestTheHostLoopbackBlock()

    def _vpn_rules(self, rig, tmp_path: Path) -> list[list[str]]:
        return [r for r in rig._chain(tmp_path) if any(t.startswith("istota-vpn:") for t in r)]

    def test_the_browser_reaches_the_proxy_port_and_no_other(self, rig, tmp_path):
        host, port = VPN_PROXY
        assert host == "vpn"
        rig._run(tmp_path, {})
        assert rig._verdict(tmp_path, BROWSER, "tcp", port, dst=VPN) == "RETURN"
        assert rig._verdict(tmp_path, BROWSER, "udp", port, dst=VPN) == "DROP"
        assert rig._verdict(tmp_path, BROWSER, "tcp", 8000, dst=VPN) == "DROP"
        assert rig._verdict(tmp_path, BROWSER, "tcp", port, dst=BROWSER_NETWORK_PEER) == "DROP"

    def test_the_daemon_reaches_the_proxy(self, rig, tmp_path):
        rig._run(tmp_path, self.LOCAL_VM)
        assert rig._verdict(tmp_path, BROWSER_NETWORK_PEER, "tcp", VPN_PROXY[1], dst=VPN) != "DROP"

    @pytest.mark.parametrize("dest", [
        BROWSER_NETWORK_PEER, BROWSER, DEVBOX, "169.254.169.254", "168.63.129.16", "10.0.0.1", "192.168.1.1",
        "100.64.0.1",
    ])
    def test_it_opens_nothing_to_a_private_address(self, rig, tmp_path, dest):
        rig._run(tmp_path, {})
        for proto, port in (("tcp", 80), ("tcp", VPN_PROXY[1]), ("udp", 53)):
            assert rig._verdict(tmp_path, VPN, proto, port, dst=dest) == "DROP"

    def test_it_drops_what_the_browser_drops(self, rig, tmp_path):
        rig._run(tmp_path, {})
        drops = {r[r.index("-d") + 1] for r in self._vpn_rules(rig, tmp_path) if "DROP" in r}
        assert drops == WANTED

    def test_it_reaches_its_wireguard_server(self, rig, tmp_path):
        rig._run(tmp_path, self.LOCAL_VM)
        assert rig._verdict(tmp_path, VPN, "udp", 51820, dst="192.0.2.10") != "DROP"

    def test_replies_pass_before_any_drop(self, rig, tmp_path):
        rig._run(tmp_path, {})
        rules = [r for r in self._vpn_rules(rig, tmp_path) if r[r.index("-s") + 1] == VPN]
        assert rules[0][rules[0].index("--ctstate") + 1] == "ESTABLISHED,RELATED"
        assert rules[0][rules[0].index("-j") + 1] == "RETURN"
        assert {r[r.index("-j") + 1] for r in rules[1:]} == {"DROP"}

    def test_the_host_loopback_returns_do_not_let_it_through(self, rig, tmp_path):
        rig._run(tmp_path, self.LOCAL_VM)
        assert rig._verdict(tmp_path, VPN, "tcp", 11434) == "DROP"
        assert rig._verdict(tmp_path, VPN, "udp", 53) == "DROP"

    def test_a_browser_grant_opens_nothing_for_it(self, rig, tmp_path):
        env = {"ISTOTA_STACK_BIN": TestTheBrowserFirewall()._stack_bin(tmp_path, "10.0.0.5\n")}
        rig._run(tmp_path, env)
        (tmp_path / "grant-answer").write_text("10.0.0.5\n10.0.0.9\n")
        rig._run(tmp_path, env, args=["--browser-grants"])
        for dest in ("10.0.0.5", "10.0.0.9"):
            assert rig._verdict(tmp_path, BROWSER, "tcp", 443, dst=dest) == "RETURN"
            assert rig._verdict(tmp_path, VPN, "tcp", 443, dst=dest) == "DROP"
        assert rig._verdict(tmp_path, BROWSER, "tcp", VPN_PROXY[1], dst=VPN) == "RETURN"

    def test_the_proxied_listener_does_not_let_it_through(self, rig, tmp_path):
        rig._run(tmp_path, {"INGRESS": "proxied", "LISTEN_ADDR": "10.0.0.5", "UPSTREAM_PROXY": "10.0.0.2"})
        assert rig._verdict(tmp_path, VPN, "tcp", 8080, dst="172.18.0.3") == "DROP"
        returns = [r for r in rig._chain(tmp_path) if "--ctorigdst" in r and "RETURN" in r]
        assert [r[r.index("-s") + 1] for r in returns] == ["10.0.0.2"]

    def test_a_rerun_converges_and_the_subnet_moves_it(self, rig, tmp_path):
        rig._run(tmp_path, self.LOCAL_VM)
        first = rig._chain(tmp_path)
        rig._run(tmp_path, self.LOCAL_VM)
        assert rig._chain(tmp_path) == first
        rig._run(tmp_path, {**self.LOCAL_VM, "ISTOTA_BROWSER_SUBNET": "10.77.3.0/24"})
        assert VPN not in {r[r.index("-s") + 1] for r in self._vpn_rules(rig, tmp_path)}
        assert rig._verdict(tmp_path, "10.77.3.2", "tcp", VPN_PROXY[1], dst="10.77.3.3") == "RETURN"
        assert rig._verdict(tmp_path, "10.77.3.3", "tcp", 80, dst="10.77.3.129") == "DROP"

    def test_no_vpn_setting_is_read(self):
        """A config save runs only --browser-grants, so a rule that waited for the
        setting would be missing after the VPN is turned on."""
        assert not re.search(r"\$\{?(ISTOTA_)?VPN_(?!COMMENT)", EGRESS_SH.read_text())


class TestTheTunnelFirewall:
    """The tunnel's container (docker-compose.tunnel.yml) passes on whatever a route in
    Cloudflare's dashboard names, by address too. The host-loopback block alone left it
    the Mac's allowed ports, and nothing closed the LAN or the VM. Matched on the
    interface, since its address is Docker's to pick."""

    LOOPBACK = {"HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": GATEWAY, "HOST_LOOPBACK_ALLOW": "11434"}
    SOURCE = "172.20.0.3"
    NGINX = "172.20.0.2"

    @pytest.fixture
    def rig(self):
        return TestTheHostLoopbackBlock()

    def _verdict(self, rig, tmp_path, dst, proto, dport, *, oface="eth0", iface=None):
        return _first_verdict(rig._chain(tmp_path), self.SOURCE, dst, proto, dport,
                              iface=(iface or TUNNEL_BRIDGE, oface))

    @pytest.mark.parametrize("env", [{}, LOOPBACK], ids=["server", "mac"])
    @pytest.mark.parametrize("dest", [
        "169.254.169.254", "168.63.129.16", "10.0.0.1", "192.168.1.1", "100.64.0.1", GATEWAY, "172.18.0.3",
    ])
    def test_it_reaches_no_private_address(self, rig, tmp_path, env, dest):
        rig._run(tmp_path, env)
        for port in (80, 443, 8080, 11434):
            assert self._verdict(rig, tmp_path, dest, "tcp", port) == "DROP", port
        assert self._verdict(rig, tmp_path, dest, "udp", 443) == "DROP"

    @pytest.mark.parametrize("env", [{}, LOOPBACK], ids=["server", "mac"])
    def test_it_reaches_cloudflare_a_resolver_and_nginxs_public_listener(self, rig, tmp_path, env):
        rig._run(tmp_path, env)
        assert self._verdict(rig, tmp_path, "198.51.100.7", "udp", 7844) != "DROP"
        assert self._verdict(rig, tmp_path, "198.51.100.7", "tcp", 7844) != "DROP"
        for proto in ("udp", "tcp"):
            assert self._verdict(rig, tmp_path, "192.168.1.1", proto, 53) == "RETURN"
        assert self._verdict(rig, tmp_path, self.NGINX, "tcp", 8080, oface=TUNNEL_BRIDGE) == "RETURN"

    def test_the_listeners_port_opens_it_nowhere_else(self, rig, tmp_path):
        """Port 80 on the same nginx is the local name's, and 8080 elsewhere is not nginx."""
        rig._run(tmp_path, {})
        assert self._verdict(rig, tmp_path, self.NGINX, "tcp", 80, oface=TUNNEL_BRIDGE) == "DROP"
        assert self._verdict(rig, tmp_path, "172.18.0.3", "tcp", 8080, oface="br-other") == "DROP"

    def test_no_other_container_is_matched(self, rig, tmp_path):
        rig._run(tmp_path, {})
        assert self._verdict(rig, tmp_path, "192.168.1.1", "tcp", 80, iface="br-other") != "DROP"
        # What Docker forwards to nginx over the tunnel's network from anywhere else.
        assert self._verdict(rig, tmp_path, self.NGINX, "tcp", 80, iface="eth0", oface=TUNNEL_BRIDGE) != "DROP"

    def test_replies_pass_first(self, rig, tmp_path):
        rig._run(tmp_path, self.LOOPBACK)
        ours = [r for r in rig._chain(tmp_path) if "-i" in r and TUNNEL_BRIDGE in r]
        assert ours[0][ours[0].index("--ctstate") + 1] == "ESTABLISHED,RELATED"
        assert ours[0][ours[0].index("-j") + 1] == "RETURN"

    def test_it_opens_nothing_to_the_vm(self, rig, tmp_path):
        import json

        rig._run(tmp_path, {})
        rules = [r for r in json.loads((tmp_path / "chain.json.INPUT").read_text()) if TUNNEL_BRIDGE in r]
        assert len(rules) == 1
        assert rules[0][:6] == ["-i", TUNNEL_BRIDGE, "-m", "conntrack", "!", "--ctstate"]
        assert rules[0][-2:] == ["-j", "DROP"]
        assert not {"-s", "-d", "-p"} & set(rules[0])

    def test_a_rerun_converges(self, rig, tmp_path):
        import json

        rig._run(tmp_path, self.LOOPBACK)
        first = rig._chain(tmp_path), json.loads((tmp_path / "chain.json.INPUT").read_text())
        rig._run(tmp_path, self.LOOPBACK)
        assert (rig._chain(tmp_path), json.loads((tmp_path / "chain.json.INPUT").read_text())) == first


class TestTheHostLoopbackBlock:
    """HOST_LOOPBACK_BLOCK=1: no container reaches the host gateway (on the local
    VM, Lima's address for the Mac's loopback) but on its DNS port and the TCP
    ports in HOST_LOOPBACK_ALLOW. Stage 1 of the local-VM spec measured Lima's DNS
    at the gateway itself, so port 53 there stays open; a devbox gets neither."""

    def _run(self, tmp_path: Path, env: dict, *, ok: bool = True, args: tuple | list = ()) -> subprocess.CompletedProcess:
        bindir = tmp_path / "bin"
        bindir.mkdir(exist_ok=True)
        stub = bindir / "iptables"
        write_stub(stub, STATEFUL_IPTABLES)
        run_env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("HOST_", "INGRESS", "ISTOTA_DEVBOX_SUBNET", "ISTOTA_BROWSER_"))
        }
        run_env.update(PATH=f"{bindir}:{os.environ['PATH']}",
                       ISTOTA_EGRESS_GATED_MARK=str(tmp_path / "gated-rules-in"),
                       IPT_STATE=str(tmp_path / "chain.json"), IPT_CALLS=str(tmp_path / "calls"))
        run_env.update(env)
        result = subprocess.run(["bash", str(EGRESS_SH), *args], capture_output=True,
                                text=True, env=run_env, timeout=30)
        if ok:
            assert result.returncode == 0, result.stderr
        return result

    def _chain(self, tmp_path: Path) -> list[list[str]]:
        import json

        return json.loads((tmp_path / "chain.json").read_text())

    def _loopback_rules(self, tmp_path: Path) -> list[list[str]]:
        return [r for r in self._chain(tmp_path)
                if any(t.startswith(LOOPBACK_COMMENT_PREFIX) for t in r)]

    def _verdict(self, tmp_path: Path, src: str, proto: str, dport: int, dst: str = GATEWAY):
        return _first_verdict(self._chain(tmp_path), src, dst, proto, dport)

    def test_off_unless_asked(self, tmp_path):
        self._run(tmp_path, {"HOST_GATEWAY_ADDR": GATEWAY})
        assert self._loopback_rules(tmp_path) == []
        assert self._verdict(tmp_path, CONTAINER, "tcp", 8080) != "DROP"

    def test_the_gateway_is_closed_but_for_its_dns(self, tmp_path):
        self._run(tmp_path, {"HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": GATEWAY})
        assert self._verdict(tmp_path, CONTAINER, "tcp", 8080) == "DROP"
        assert self._verdict(tmp_path, CONTAINER, "tcp", 22) == "DROP"
        assert self._verdict(tmp_path, CONTAINER, "udp", 53) == "RETURN"
        assert self._verdict(tmp_path, CONTAINER, "tcp", 53) == "RETURN"
        assert self._verdict(tmp_path, CONTAINER, "tcp", 443, dst="1.1.1.1") != "DROP"
        assert self._verdict(tmp_path, CONTAINER, "tcp", 8080, dst="192.168.5.3") != "DROP"

    @pytest.mark.parametrize("allow", ["11434 1234", "11434,1234", " 11434  1234 "])
    def test_an_allowed_port_stays_open_to_a_container_and_not_to_a_devbox(self, tmp_path, allow):
        self._run(tmp_path, {"HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": GATEWAY,
                             "HOST_LOOPBACK_ALLOW": allow})
        assert self._verdict(tmp_path, CONTAINER, "tcp", 11434) == "RETURN"
        assert self._verdict(tmp_path, CONTAINER, "tcp", 1234) == "RETURN"
        assert self._verdict(tmp_path, CONTAINER, "udp", 1234) == "DROP"
        assert self._verdict(tmp_path, CONTAINER, "tcp", 8080) == "DROP"
        assert self._verdict(tmp_path, DEVBOX, "tcp", 11434) == "DROP"
        assert self._verdict(tmp_path, DEVBOX, "udp", 53) == "DROP"

    def test_the_devbox_exception_follows_the_subnet(self, tmp_path):
        self._run(tmp_path, {"HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": GATEWAY,
                             "HOST_LOOPBACK_ALLOW": "11434", "ISTOTA_DEVBOX_SUBNET": "172.31.0.0/24"})
        assert self._verdict(tmp_path, "172.31.0.5", "tcp", 11434) == "DROP"
        assert self._verdict(tmp_path, DEVBOX, "tcp", 11434) == "RETURN"
        assert self._verdict(tmp_path, DEVBOX, "tcp", 8080) == "DROP"

    def test_a_changed_allow_list_replaces_the_old_set(self, tmp_path):
        on = {"HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": GATEWAY}
        self._run(tmp_path, {**on, "HOST_LOOPBACK_ALLOW": "11434 1234"})
        self._run(tmp_path, {**on, "HOST_LOOPBACK_ALLOW": "1234"})
        assert self._verdict(tmp_path, CONTAINER, "tcp", 11434) == "DROP"
        assert self._verdict(tmp_path, CONTAINER, "tcp", 1234) == "RETURN"
        fresh = tmp_path / "fresh"
        fresh.mkdir()
        self._run(fresh, {**on, "HOST_LOOPBACK_ALLOW": "1234"})
        assert self._chain(tmp_path) == self._chain(fresh)

    def test_a_rerun_converges(self, tmp_path):
        env = {"HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": GATEWAY, "HOST_LOOPBACK_ALLOW": "11434"}
        self._run(tmp_path, env)
        first = self._chain(tmp_path)
        assert self._loopback_rules(tmp_path)
        self._run(tmp_path, env)
        assert self._chain(tmp_path) == first

    def test_turning_it_off_removes_only_its_rules(self, tmp_path):
        self._run(tmp_path, {"HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": GATEWAY})
        assert self._loopback_rules(tmp_path)
        self._run(tmp_path, {"HOST_LOOPBACK_BLOCK": "0", "HOST_GATEWAY_ADDR": GATEWAY})
        assert self._loopback_rules(tmp_path) == []
        assert self._verdict(tmp_path, CONTAINER, "tcp", 8080) != "DROP"
        assert self._verdict(tmp_path, DEVBOX, "tcp", 8080) == "DROP"

    def test_every_rule_carries_the_one_comment_and_goes_to_the_front(self, tmp_path):
        self._run(tmp_path, {"HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": GATEWAY,
                             "HOST_LOOPBACK_ALLOW": "11434"})
        rules = self._loopback_rules(tmp_path)
        assert len(rules) == 4
        assert {r[r.index("--comment") + 1] for r in rules} == {rules[0][rules[0].index("--comment") + 1]}
        assert all(r[r.index("-d") + 1] == GATEWAY for r in rules)
        import json

        for line in (tmp_path / "calls").read_text().splitlines():
            call = json.loads(line)
            assert call[:2] == ["-w", "5"], call
            assert "-A" not in call, call
            if "-I" in call:
                assert call[call.index("-I") + 1:call.index("-I") + 3] in (["DOCKER-USER", "1"], ["INPUT", "1"])

    @pytest.mark.parametrize("gateway", ["", "lima-host", "192.168.5", "192.168.5.256"])
    def test_without_a_usable_gateway_it_fails_and_the_devbox_drops_stand(self, tmp_path, gateway):
        result = self._run(tmp_path, {"HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": gateway}, ok=False)
        assert result.returncode != 0
        assert "HOST_GATEWAY_ADDR" in result.stderr
        assert self._verdict(tmp_path, DEVBOX, "tcp", 8080) == "DROP"

    @pytest.mark.parametrize("allow", ["11434 http", "0", "65536", "11434 -1", "1e3"])
    def test_an_unreadable_allow_list_allows_nothing(self, tmp_path, allow):
        result = self._run(tmp_path, {"HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": GATEWAY,
                                      "HOST_LOOPBACK_ALLOW": allow}, ok=False)
        assert result.returncode != 0
        assert "HOST_LOOPBACK_ALLOW" in result.stderr
        assert self._verdict(tmp_path, CONTAINER, "tcp", 11434) == "DROP"
        assert self._verdict(tmp_path, CONTAINER, "udp", 53) == "RETURN"

    def test_a_switch_that_is_not_0_or_1_still_blocks(self, tmp_path):
        result = self._run(tmp_path, {"HOST_LOOPBACK_BLOCK": "yes", "HOST_GATEWAY_ADDR": GATEWAY}, ok=False)
        assert result.returncode != 0
        assert "HOST_LOOPBACK_BLOCK" in result.stderr
        assert self._verdict(tmp_path, CONTAINER, "tcp", 8080) == "DROP"

    def test_a_proxied_listener_failure_does_not_skip_the_block(self, tmp_path):
        result = self._run(tmp_path, {"HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": GATEWAY,
                                      "INGRESS": "proxied", "LISTEN_ADDR": "10.0.0.5",
                                      "UPSTREAM_PROXY": ""}, ok=False)
        assert result.returncode != 0
        assert self._verdict(tmp_path, CONTAINER, "tcp", 8080) == "DROP"


class TestTheLocalNetworkBlock:
    """HOST_PRIVATE_BLOCK=1: no container opens a private address but its DNS and the
    addresses in HOST_PRIVATE_ALLOW. Off by default, for a Nextcloud or a model
    server on the local network."""

    COMMENT_PREFIX = "istota-private:"
    ON = {"HOST_PRIVATE_BLOCK": "1"}
    LAN = ["169.254.169.254", "168.63.129.16", "10.0.0.1", "172.20.0.3", "192.168.1.1", "100.64.0.1"]
    BRIDGE = "br-0a1b2c3d4e5f"

    @pytest.fixture
    def rig(self):
        return TestTheHostLoopbackBlock()

    def _rules(self, rig, tmp_path: Path) -> list[list[str]]:
        return [r for r in rig._chain(tmp_path) if any(t.startswith(self.COMMENT_PREFIX) for t in r)]

    def _verdict(self, rig, tmp_path, dst, dport=443, *, src=CONTAINER, proto="tcp", iface=(BRIDGE, "eth0")):
        return _first_verdict(rig._chain(tmp_path), src, dst, proto, dport, iface)

    @pytest.mark.parametrize("env", [
        {}, {"HOST_PRIVATE_BLOCK": ""}, {"HOST_PRIVATE_BLOCK": "0"}, {"HOST_PRIVATE_ALLOW": "10.0.0.5"},
    ])
    def test_off_unless_asked(self, rig, tmp_path, env):
        rig._run(tmp_path, env)
        assert self._rules(rig, tmp_path) == []
        assert self._verdict(rig, tmp_path, "192.168.1.1") != "DROP"

    @pytest.mark.parametrize("source", [CONTAINER, BROWSER_NETWORK_PEER])
    def test_the_daemon_meets_a_drop_for_each_range_and_a_listed_address_passes(self, rig, tmp_path, source):
        """The daemon is on the default network and on the browser's."""
        rig._run(tmp_path, {**self.ON, "HOST_PRIVATE_ALLOW": "192.168.1.20"})
        for dest in self.LAN:
            assert self._verdict(rig, tmp_path, dest, src=source) == "DROP", dest
        assert self._verdict(rig, tmp_path, "192.168.1.20", src=source) == "RETURN"
        assert self._verdict(rig, tmp_path, "1.1.1.1", src=source) != "DROP"

    def test_it_drops_what_a_devbox_drops(self, rig, tmp_path):
        rig._run(tmp_path, self.ON)
        assert {r[r.index("-d") + 1] for r in self._rules(rig, tmp_path) if "DROP" in r} == WANTED

    @pytest.mark.parametrize("allow", [
        "10.0.0.5 192.168.8.0/24 10.0.1.9:8443 10.2.0.0/16:993",
        "10.0.0.5,192.168.8.0/24, 10.0.1.9:8443,10.2.0.0/16:993",
        " 010.000.000.005  192.168.8.0/24 10.0.1.9/32:8443 10.2.0.0/16:993 ",
    ])
    def test_an_entry_is_an_address_or_a_range_with_an_optional_tcp_port(self, rig, tmp_path, allow):
        rig._run(tmp_path, {**self.ON, "HOST_PRIVATE_ALLOW": allow})
        assert self._verdict(rig, tmp_path, "10.0.0.5", 8080) == "RETURN"
        assert self._verdict(rig, tmp_path, "10.0.0.5", 5000, proto="udp") == "RETURN"
        assert self._verdict(rig, tmp_path, "10.0.0.6", 8080) == "DROP"
        assert self._verdict(rig, tmp_path, "192.168.8.77", 8080) == "RETURN"
        assert self._verdict(rig, tmp_path, "192.168.9.77", 8080) == "DROP"
        assert self._verdict(rig, tmp_path, "10.0.1.9", 8443) == "RETURN"
        assert self._verdict(rig, tmp_path, "10.0.1.9", 8080) == "DROP"
        assert self._verdict(rig, tmp_path, "10.0.1.9", 8443, proto="udp") == "DROP"
        assert self._verdict(rig, tmp_path, "10.2.3.4", 993) == "RETURN"
        assert self._verdict(rig, tmp_path, "10.2.3.4", 143) == "DROP"

    def test_dns_and_the_stacks_own_traffic_pass(self, rig, tmp_path):
        rig._run(tmp_path, self.ON)
        for proto in ("udp", "tcp"):
            assert self._verdict(rig, tmp_path, "192.168.1.1", 53, proto=proto) == "RETURN"
        # nginx to web on one bridge, and a published port, rewritten to its container.
        for out in (self.BRIDGE, "br-ffffffffffff"):
            assert self._verdict(rig, tmp_path, "172.18.0.3", 8766, iface=(self.BRIDGE, out)) != "DROP"

    def test_only_what_a_container_opens_is_dropped(self, rig, tmp_path):
        """A client on the local network connects to nginx, and nginx answers it."""
        rig._run(tmp_path, self.ON)
        assert self._verdict(rig, tmp_path, "172.18.0.4", src="192.168.1.50", iface=("eth0", self.BRIDGE)) != "DROP"
        rules = self._rules(rig, tmp_path)
        # By direction, so a connection a container opened before the block is cut.
        assert rules[0][rules[0].index("--ctdir") + 1] == "REPLY"
        assert rules[0][rules[0].index("-j") + 1] == "RETURN"
        assert not any("--ctstate" in r for r in rules)
        assert all(r[:5] == ["-i", "br-+", "!", "-o", "br-+"] for r in rules)

    def test_an_entry_opens_nothing_to_a_devbox_the_browser_or_the_vpn(self, rig, tmp_path):
        rig._run(tmp_path, {**self.ON, "HOST_PRIVATE_ALLOW": "10.0.0.5"})
        for source in (DEVBOX, BROWSER, VPN):
            assert self._verdict(rig, tmp_path, "10.0.0.5", src=source) == "DROP"
            assert self._verdict(rig, tmp_path, "10.0.0.5", 53, src=source, proto="udp") == "DROP"

    def test_the_host_gateway_keeps_its_own_list(self, rig, tmp_path):
        rig._run(tmp_path, {**self.ON, "HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": GATEWAY,
                            "HOST_LOOPBACK_ALLOW": "11434", "HOST_PRIVATE_ALLOW": GATEWAY})
        assert self._verdict(rig, tmp_path, GATEWAY, 11434) == "RETURN"
        assert self._verdict(rig, tmp_path, GATEWAY, 53, proto="udp") == "RETURN"
        assert self._verdict(rig, tmp_path, GATEWAY, 8080) == "DROP"

    def test_a_browser_grant_needs_no_entry(self, rig, tmp_path):
        stub = tmp_path / "stack-stub"
        write_stub(stub, "#!/bin/sh\necho 10.0.0.5\n")
        rig._run(tmp_path, {**self.ON, "ISTOTA_STACK_BIN": str(stub)})
        assert self._verdict(rig, tmp_path, "10.0.0.5", src=BROWSER) == "RETURN"
        assert self._verdict(rig, tmp_path, "10.0.0.5") == "DROP"

    def test_a_rerun_converges_and_a_changed_list_replaces_the_old(self, rig, tmp_path):
        rig._run(tmp_path, {**self.ON, "HOST_PRIVATE_ALLOW": "10.0.0.5 10.0.0.6:443"})
        first = rig._chain(tmp_path)
        rig._run(tmp_path, {**self.ON, "HOST_PRIVATE_ALLOW": "10.0.0.5 10.0.0.6:443"})
        assert rig._chain(tmp_path) == first
        rig._run(tmp_path, {**self.ON, "HOST_PRIVATE_ALLOW": "10.0.0.6:443"})
        assert self._verdict(rig, tmp_path, "10.0.0.5") == "DROP"
        assert self._verdict(rig, tmp_path, "10.0.0.6") == "RETURN"

    def test_turning_it_off_removes_only_its_rules(self, rig, tmp_path):
        rig._run(tmp_path, {})
        without = rig._chain(tmp_path)
        rig._run(tmp_path, {**self.ON, "HOST_PRIVATE_ALLOW": "10.0.0.5"})
        assert self._rules(rig, tmp_path)
        rig._run(tmp_path, {"HOST_PRIVATE_BLOCK": "0", "HOST_PRIVATE_ALLOW": "10.0.0.5"})
        assert rig._chain(tmp_path) == without

    @pytest.mark.parametrize("bad", [
        "nas.example.test", "10.0.0.256", "10.0.0", "10.0.0.0/33", "0.0.0.0/0", "10.0.0.5:0", "10.0.0.5:65536",
        "10.0.0.5:https", "10.0.0.5:", "fd00::5", "10.0.0.5;id", "*",
    ])
    def test_a_list_it_cannot_read_allows_nothing_and_fails_the_unit(self, rig, tmp_path, bad):
        result = rig._run(tmp_path, {**self.ON, "HOST_PRIVATE_ALLOW": f"10.0.0.7 {bad} 10.0.0.8"}, ok=False)
        assert result.returncode != 0
        assert f"HOST_PRIVATE_ALLOW: '{bad}'" in result.stderr
        for dest in (*self.LAN, "10.0.0.7", "10.0.0.8"):
            assert self._verdict(rig, tmp_path, dest) == "DROP", dest
        assert self._verdict(rig, tmp_path, "192.168.1.1", 53, proto="udp") == "RETURN"
        # The other sets are written all the same.
        assert self._verdict(rig, tmp_path, "10.0.0.7", 53, src=BROWSER) == "DROP"

    def test_a_switch_that_is_not_0_or_1_still_blocks(self, rig, tmp_path):
        result = rig._run(tmp_path, {"HOST_PRIVATE_BLOCK": "yes"}, ok=False)
        assert result.returncode != 0
        assert "HOST_PRIVATE_BLOCK" in result.stderr
        assert self._verdict(rig, tmp_path, "192.168.1.1") == "DROP"

    def test_the_mark_says_that_these_settings_alone_failed(self, rig, tmp_path):
        """istota-stack keeps the browser and a proxied nginx on it."""
        mark = tmp_path / "gated-rules-in"
        bad = {**self.ON, "HOST_PRIVATE_ALLOW": "nas"}
        rig._run(tmp_path, bad, ok=False)
        assert mark.exists()
        rig._run(tmp_path, self.ON)
        assert not mark.exists()
        for other in ({"ISTOTA_BROWSER_SUBNET": "nas"}, {"ISTOTA_DEVBOX_SUBNET": "nas"},
                      {"INGRESS": "proxied", "LISTEN_ADDR": "10.0.0.5", "UPSTREAM_PROXY": ""}):
            mark.touch()
            rig._run(tmp_path, {**bad, **other}, ok=False)
            assert not mark.exists(), other


class TestProvision:
    """What provision.sh installs, read off the script: running it is the VM's."""

    TEXT = PROVISION.read_text() if PROVISION.exists() else ""

    def test_a_running_stack_is_brought_up_by_the_istota_stack_it_installs(self):
        """An update runs the previous release's istota-stack, so what the new
        one's `compose()` sets (the journald driver, #712) reaches the containers
        only if provision.sh, which `update` execs last, brings them up again."""
        installed = self.TEXT.index('install -m 0755 "${HERE}/istota-stack" /usr/local/sbin/istota-stack')
        compared = self.TEXT.index(
            'cmp -s "${HERE}/istota-stack" /usr/local/sbin/istota-stack || stack_command_changed=1')
        assert compared < installed, "the comparison must read the old istota-stack, before it is replaced"
        stack = self.TEXT.split("# --- The stack ---", 1)[1]
        assert self.TEXT.index("# --- The stack ---") > installed
        up = re.search(
            r'^if \[ -n "\$stack_command_changed" \] && systemctl is-active --quiet istota-stack\.service; then\n'
            r"\s+/usr/local/sbin/istota-stack up \\\n\s+\|\| log ", stack, re.M)
        assert up, "provision.sh does not bring a running stack up with a new istota-stack"
        assert stack.index(up.group(0)) < stack.index('"${STACK}/.provisioned.tmp"')

    def test_an_unchanged_istota_stack_leaves_a_running_stack_alone(self):
        """A play provisions before its apply: an `up` there would start the stack
        on a host.env its config does not match yet. Only `up` behind the guard."""
        assert self.TEXT.count("/usr/local/sbin/istota-stack up") == 1

    def test_it_carries_the_host_bounds(self):
        """The values the bare-metal role set, ported when the role went."""
        for line in ("SystemMaxUse=500M", "SystemMaxFileSize=50M", "num_logs = 5",
                     "max_log_file = 6", "max_log_file_action = ROTATE",
                     "zram-size = ram / 2", "compression-algorithm = zstd",
                     "swap-priority = 100", "kernel.unprivileged_userns_clone = 1"):
            assert line in self.TEXT, line

    def test_docker_keeps_the_client_address(self):
        assert '"userland-proxy": False' in self.TEXT

    def test_it_installs_every_host_file(self):
        for name in ("istota-stack.service", "istota-devbox-egress.service",
                     "istota-egress-hold.service", "istota-browser-grants.service", "istota-browser-grants.timer",
                     "istota-browser-watchdog.service", "istota-browser-watchdog.timer",
                     "istota-certbot.service", "istota-certbot.timer", "mount-nextcloud.service",
                     "istota-config-apply.service", "istota-config-apply.path",
                     "istota-config-apply.timer", "istota-setup.service",
                     "istota-vpn-watch.service", "istota-vpn-watch.timer"):
            assert (HOST / name).is_file(), name
            assert name in self.TEXT, name
        for script in ("istota-stack", "istota-devbox-egress.sh", "istota-egress-hold.sh",
                       "istota-browser-watchdog.sh",
                       "istota-certbot", '"${HERE}/istota"'):
            assert script in self.TEXT, script

    def test_the_apparmor_profile_is_loaded_before_the_stack(self):
        assert "apparmor_parser -r /etc/apparmor.d/istota" in self.TEXT
        stack = _unit(HOST / "istota-stack.service")
        assert "apparmor.service" in stack["Unit"]["After"]
        assert "istota-devbox-egress.service" in stack["Unit"]["After"]

    def test_the_stack_requires_the_mount_in_nextcloud_mode(self):
        assert "Requires=mount-nextcloud.service\nAfter=mount-nextcloud.service" in self.TEXT
        mount = _unit(HOST / "mount-nextcloud.service")
        assert mount["Service"]["Type"] == "notify"
        assert mount["Service"]["User"] == "10001"
        assert "--config /srv/app/istota/rclone.conf" in mount["Service"]["ExecStart"]

    def test_the_vfs_cache_is_somewhere_the_mount_user_can_write(self):
        """The user's home is /srv/app/istota, root's; rclone's default cache there is
        refused and the cache silently disabled (the vm tier found it)."""
        mount = _unit(HOST / "mount-nextcloud.service")
        assert mount["Service"]["CacheDirectory"] == "istota-rclone"
        assert "--cache-dir /var/cache/istota-rclone" in mount["Service"]["ExecStart"]


class TestTheHostFolder:
    """STORAGE=host-folder: a folder on the Mac, shared into the local VM by
    Lima, is the workspace mount. provision.sh installs istota-stack and so
    cannot source it; each carries the directory rule, held equal here."""

    TEXT = PROVISION.read_text() if PROVISION.exists() else ""
    STACK = (HOST / "istota-stack").read_text()

    @staticmethod
    def _function(text: str) -> str:
        match = re.search(r"^mount_dir_for_storage\(\) \{.*?^\}", text, re.M | re.S)
        assert match, "mount_dir_for_storage is defined"
        return match.group(0)

    def test_both_scripts_carry_the_same_rule(self):
        assert self._function(self.TEXT) == self._function(self.STACK)

    @pytest.mark.parametrize("storage,expected", [
        ("host-folder", "/srv/mount/host-folder"),
        ("nextcloud", "/srv/mount/nextcloud/content"),
        ("local", "/srv/mount/nextcloud/content"),
        ("", "/srv/mount/nextcloud/content"),
    ])
    def test_the_directory_follows_storage(self, storage, expected):
        script = f"set -euo pipefail\n{self._function(self.TEXT)}\nmount_dir_for_storage \"$1\""
        result = subprocess.run(["bash", "-c", script, "_", storage], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected

    def test_the_stack_waits_for_the_folder_and_only_in_that_mode(self):
        block = self.TEXT.split('if [ "$(host_env STORAGE)" = "host-folder" ]; then', 1)
        assert len(block) == 2, "provision.sh has no host-folder branch"
        branch, rest = block[1].split("\nelse\n", 1)
        assert '"${dropin}/host-folder.conf"' in branch
        assert "RequiresMountsFor=${MOUNT_DIR}" in branch
        assert 'rm -f "${dropin}/host-folder.conf"' in rest.split("\nfi\n", 1)[0]

    def test_neither_script_changes_the_folders_mode_or_owner(self):
        """The folder is the user's own on the Mac, and a guest chmod reaches it
        (Stage 1). `install -d -m 0755` on an existing directory sets its mode."""
        for name, text in (("provision.sh", self.TEXT), ("istota-stack", self.STACK)):
            creates = [line for line in text.splitlines()
                       if "install -d" in line and '"$MOUNT_DIR"' in line]
            assert creates, name
            for line in creates:
                assert '[ -n "$host_folder" ] ||' in line, (name, line)
        nextcloud = self.TEXT.split('if [ "$(host_env STORAGE)" = "nextcloud" ]; then', 1)[1].split("\nfi\n", 1)[0]
        for line in self.TEXT.splitlines():
            if '"$MOUNT_DIR"' in line and re.search(r"\b(chown|chmod)\b", line):
                assert line in nextcloud.splitlines(), line


class TestChangedFile:
    """A file written under a hardened umask before `umask 022` landed keeps its
    content, so it is never rewritten; the mode has to be set anyway (#714)."""

    TEXT = PROVISION.read_text() if PROVISION.exists() else ""

    def _run(self, path: Path, content: str) -> subprocess.CompletedProcess:
        function = re.search(r"^changed_file\(\) \{.*?^\}", self.TEXT, re.M | re.S)
        assert function, "provision.sh defines changed_file"
        script = (
            "set -euo pipefail\numask 027\n"
            f"{function.group(0)}\n"
            'if changed_file "$1" "$2"; then echo changed; else echo same; fi\n'
        )
        return subprocess.run(["bash", "-c", script, "_", str(path), content],
                              capture_output=True, text=True, timeout=30)

    def test_an_unchanged_root_only_file_is_made_readable(self, tmp_path):
        path = tmp_path / "mount.conf"
        path.write_text("[Unit]\nRequires=mount-nextcloud.service\n")
        path.chmod(0o640)
        result = self._run(path, "[Unit]\nRequires=mount-nextcloud.service")
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "same"
        assert path.stat().st_mode & 0o777 == 0o644

    def test_the_files_written_outside_it_get_the_same_mode(self):
        for path in ("/etc/apt/sources.list.d/docker.sources", "/etc/docker/daemon.json"):
            assert re.search(rf"^chmod 0644 {re.escape(path)}$", self.TEXT, re.M), path

    def test_a_new_file_is_readable_under_a_hardened_umask(self, tmp_path):
        path = tmp_path / "d" / "istota.conf"
        result = self._run(path, "x = 1")
        assert result.stdout.strip() == "changed"
        assert path.read_text() == "x = 1\n"
        assert path.stat().st_mode & 0o777 == 0o644


def _provision_function(name: str) -> str:
    match = re.search(rf"^{name}\(\) \{{.*?^\}}", PROVISION.read_text(), re.M | re.S)
    assert match, f"provision.sh defines {name}"
    return match.group(0)


class TestProvisionNeverWritesARetiredKey:
    """provision.sh writes allowed_signers from host.env's RELEASE_SIGNING_KEY,
    unless release-key-history retired that key: a restore installs a backup's
    host.env and a stale role writes its own, and neither may put a retired key
    back. What is retired is istota-stack's rule, asked through `release-key`;
    these run provision.sh's own function against a stub stack directory, with
    the repository's istota-stack and real keys."""

    def _stack(self, tmp_path: Path, *, host_key: Path, allowed: Path | None, history: list[str]) -> Path:
        stack = tmp_path / "srv"
        stack.mkdir()
        (stack / "host.env").write_text(f"INGRESS=local\nRELEASE_SIGNING_KEY={rotation.pub(host_key)}\nZRAM_ENABLED=0\n")
        if allowed is not None:
            (stack / "allowed_signers").write_text(f'releases namespaces="git,istota-images" {rotation.pub(allowed)}\n')
        if history:
            (stack / "release-key-history").write_text("".join(f"{line}\n" for line in history))
        return stack

    def _run(self, tmp_path: Path, stack: Path, *, stubs: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        bindir = tmp_path / "bin"
        bindir.mkdir(exist_ok=True)
        install_flock(bindir)
        for name, body in (stubs or {}).items():
            _stub(bindir, name, body)
        script = (
            "set -euo pipefail\n"
            'log() { echo "[provision] $*"; }\n'
            'host_env() { awk -F= -v k="$1" \'$1 == k { sub(/^[^=]*=/, ""); v = $0 } END { if (v != "") print v }\' "$HOST_ENV"; }\n'
            f"{_provision_function('changed_file')}\n"
            f"{_provision_function('write_release_key')}\n"
            'release_key_repaired=""\n'
            'write_release_key "$(host_env RELEASE_SIGNING_KEY)"\n'
            'echo "repaired=${release_key_repaired}"\n'
        )
        env = {"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(tmp_path), "LANG": "C.UTF-8",
               "STACK": str(stack), "HOST_ENV": str(stack / "host.env"), "HERE": str(HOST),
               "ISTOTA_STACK_LOCK_WAIT": "5", "ISTOTA_MOUNT_DIR": str(tmp_path / "mount")}
        return subprocess.run(["bash", "-c", f'STACK="$STACK"; HOST_ENV="$HOST_ENV"; HERE="$HERE"\n{script}'],
                              env=env, capture_output=True, text=True, timeout=60)

    @staticmethod
    def _signers(key: Path) -> str:
        return f'releases namespaces="git,istota-images" {rotation.pub(key)}\n'

    @staticmethod
    def _host_env_key(stack: Path) -> str:
        return re.search(r"^RELEASE_SIGNING_KEY=(.*)$", (stack / "host.env").read_text(), re.M).group(1)

    def test_a_retired_key_in_host_env_is_replaced_by_the_current_one(self, tmp_path):
        a = rotation.keygen(tmp_path / "key_a")
        b = rotation.keygen(tmp_path / "key_b")
        history = [f"1 {rotation.fp(a)} {rotation.fp(b)} 2027-01-15T10:22:03Z rotation"]
        stack = self._stack(tmp_path, host_key=a, allowed=b, history=history)
        result = self._run(tmp_path, stack)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (stack / "allowed_signers").read_text() == self._signers(b)
        assert self._host_env_key(stack) == rotation.pub(b)
        assert "INGRESS=local" in (stack / "host.env").read_text() and "ZRAM_ENABLED=0" in (stack / "host.env").read_text()
        assert f"RELEASE_SIGNING_KEY in host.env is a retired key ({rotation.fp(a)}); kept {rotation.fp(b)} from allowed_signers" in result.stdout
        assert (stack / "release-key-history").read_text().splitlines() == history
        assert "repaired=1" in result.stdout

    def test_a_restore_onto_a_vm_with_no_history_keeps_the_current_key(self, tmp_path):
        """The Mac's restore: a new VM trusting B, with no history, takes a
        backup's host.env naming A. The record in the release the VM runs
        retires A, so B is kept and no line moves the VM back to A."""
        a = rotation.keygen(tmp_path / "key_a")
        b = rotation.keygen(tmp_path / "key_b")
        stack = self._stack(tmp_path, host_key=a, allowed=b, history=[])
        rotation.deployed_checkout(stack / "src", (a, b))
        result = self._run(tmp_path, stack)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (stack / "allowed_signers").read_text() == self._signers(b)
        assert self._host_env_key(stack) == rotation.pub(b)
        assert f"retired key ({rotation.fp(a)}); kept {rotation.fp(b)}" in result.stdout
        assert not (stack / "release-key-history").exists()
        assert "repaired=1" in result.stdout

    @pytest.mark.parametrize("allowed", ["retired", "missing"])
    def test_with_no_current_key_to_keep_nothing_is_written(self, tmp_path, allowed):
        a = rotation.keygen(tmp_path / "key_a")
        b = rotation.keygen(tmp_path / "key_b")
        history = [f"1 {rotation.fp(a)} {rotation.fp(b)} 2027-01-15T10:22:03Z rotation"]
        stack = self._stack(tmp_path, host_key=a, allowed=a if allowed == "retired" else None, history=history)
        host_env = (stack / "host.env").read_text()
        result = self._run(tmp_path, stack)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "WARNING" in result.stdout and "istota-stack trust-signer" in result.stdout
        assert (stack / "host.env").read_text() == host_env
        if allowed == "retired":
            assert (stack / "allowed_signers").read_text() == self._signers(a)
        else:
            assert not (stack / "allowed_signers").exists()
        assert (stack / "release-key-history").read_text().splitlines() == history
        assert "repaired=\n" in result.stdout

    def test_a_new_key_is_written_with_a_provision_line(self, tmp_path):
        a = rotation.keygen(tmp_path / "key_a")
        b = rotation.keygen(tmp_path / "key_b")
        stack = self._stack(tmp_path, host_key=b, allowed=a, history=[])
        result = self._run(tmp_path, stack)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (stack / "allowed_signers").read_text() == self._signers(b)
        (line,) = (stack / "release-key-history").read_text().splitlines()
        assert re.fullmatch(
            rf"- {re.escape(rotation.fp(a))} {re.escape(rotation.fp(b))} "
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ provision", line), line
        # istota-stack's own reader takes the line provision.sh wrote.
        read = subprocess.run(["bash", str(HOST / "istota-stack"), "release-key"], capture_output=True, text=True,
                              env={**os.environ, "ISTOTA_STACK_DIR": str(stack),
                                   "ISTOTA_MOUNT_DIR": str(tmp_path / "mount")}, timeout=60)
        assert f"retired={rotation.fp(a)}" in read.stdout.splitlines(), read.stdout + read.stderr

    def test_the_same_key_writes_no_line(self, tmp_path):
        a = rotation.keygen(tmp_path / "key_a")
        stack = self._stack(tmp_path, host_key=a, allowed=a, history=[])
        result = self._run(tmp_path, stack)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (stack / "allowed_signers").read_text() == self._signers(a)
        assert not (stack / "release-key-history").exists()

    def test_a_key_brought_back_by_trust_signer_is_written(self, tmp_path):
        """A line moving back to a key makes it current again."""
        a = rotation.keygen(tmp_path / "key_a")
        b = rotation.keygen(tmp_path / "key_b")
        history = [f"1 {rotation.fp(a)} {rotation.fp(b)} 2027-01-15T10:22:03Z rotation",
                   f"- {rotation.fp(b)} {rotation.fp(a)} 2027-03-02T08:00:11Z trust-signer"]
        stack = self._stack(tmp_path, host_key=a, allowed=a, history=history)
        result = self._run(tmp_path, stack)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "retired" not in result.stdout
        assert (stack / "allowed_signers").read_text() == self._signers(a)

    def test_without_a_fingerprint_it_writes_as_before(self, tmp_path):
        """ssh-keygen missing or failing: the walk is the safety, not provision."""
        a = rotation.keygen(tmp_path / "key_a")
        b = rotation.keygen(tmp_path / "key_b")
        history = [f"1 {rotation.fp(a)} {rotation.fp(b)} 2027-01-15T10:22:03Z rotation"]
        stack = self._stack(tmp_path, host_key=a, allowed=b, history=history)
        result = self._run(tmp_path, stack, stubs={"ssh-keygen": "exit 127\n"})
        assert result.returncode == 0, result.stdout + result.stderr
        assert "WARNING" in result.stdout
        assert (stack / "allowed_signers").read_text() == self._signers(a)

    def test_provision_writes_the_key_through_it(self):
        text = PROVISION.read_text()
        assert 'write_release_key "$signing_key"' in text
        call = text.index('write_release_key "$signing_key"')
        assert text.index('[ -z "$release_key_repaired" ] || digest="$(inputs_digest)"') > call
        header = text.split("set -euo pipefail", 1)[0]
        assert "release-key-history" in header


class TestTheOfflineRule:
    """apt-get update runs only when a package the run installs is missing (the
    Mac app spec, Stage 2). The appliance disk has every package already, so its
    first boot makes no network request; Stage 1 measured today's unconditional
    update spending about 174 s on DNS retries there."""

    TEXT = PROVISION.read_text() if PROVISION.exists() else ""

    def _run(self, tmp_path, calls_script: str, installed: dict[str, str]):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        calls = tmp_path / "calls"
        calls.touch()
        status = "\n".join(f'  {name}) echo "{state}"; exit 0 ;;' for name, state in installed.items())
        _stub(bindir, "dpkg-query", (
            '[ "$1" = -W ] || exit 2\n'
            '[ "$2" = "-f=\\${db:Status-Status}" ] || exit 2\n'
            f'case "$3" in\n{status}\n  *) echo "dpkg-query: no packages found matching $3" >&2; exit 1 ;;\nesac\n'
        ))
        _stub(bindir, "apt-get", f'echo "apt-get $*" >> {calls}\n')
        script = (
            "set -euo pipefail\napt_lists_fresh=\"\"\n"
            f"{_provision_function('package_installed')}\n"
            f"{_provision_function('apt_wait')}\n"
            f"{_provision_function('apt_install')}\n"
            f"{calls_script}\n"
        )
        result = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, timeout=30,
            env={"PATH": f"{bindir}:{os.environ['PATH']}"},
        )
        assert result.returncode == 0, result.stderr
        return calls.read_text().splitlines()

    def test_with_everything_installed_apt_is_never_called(self, tmp_path):
        calls = self._run(tmp_path, "apt_install curl git\napt_install docker-ce",
                          {"curl": "installed", "git": "installed", "docker-ce": "installed"})
        assert calls == []

    def test_a_missing_package_updates_once_and_installs_only_what_is_missing(self, tmp_path):
        calls = self._run(tmp_path, "apt_install curl git\napt_install docker-ce certbot",
                          {"curl": "installed", "docker-ce": "installed"})
        assert calls == [
            "apt-get update -qq",
            "apt-get install -y -qq --no-install-recommends git",
            "apt-get install -y -qq --no-install-recommends certbot",
        ]

    def test_a_removed_package_with_its_config_left_is_missing(self, tmp_path):
        calls = self._run(tmp_path, "apt_install fuse3", {"fuse3": "config-files"})
        assert calls == ["apt-get update -qq", "apt-get install -y -qq --no-install-recommends fuse3"]

    def test_a_failed_update_a_caller_tolerates_is_tried_again_by_the_next(self, tmp_path):
        calls = self._run(tmp_path, (
            f'apt-get() {{ echo "apt-get $*" >> {tmp_path}/calls; [ "$1" != update ] || [ -e {tmp_path}/ok ]; }}\n'
            f'apt_install optional || touch {tmp_path}/ok\napt_install certbot'), {})
        assert calls == ["apt-get update -qq", "apt-get update -qq",
                         "apt-get install -y -qq --no-install-recommends certbot"]

    def test_a_new_apt_source_updates_again_before_the_next_install(self, tmp_path):
        calls = self._run(tmp_path, 'apt_install git\napt_lists_fresh=""\napt_install docker-ce', {})
        assert calls.count("apt-get update -qq") == 2

    def test_every_install_and_update_goes_through_the_rule(self):
        body = "\n".join(line for line in self.TEXT.replace(_provision_function("apt_install"), "").splitlines()
                         if not line.lstrip().startswith("#"))
        assert "apt-get update" not in body
        assert not re.search(r"apt-get[^\n]*\binstall\b", body)
        docker = self.TEXT.split("if [ ! -f /etc/apt/sources.list.d/docker.sources ]; then", 1)
        assert len(docker) == 2, "Docker's apt source is added only when it is absent"
        block = docker[1].split("\nfi\n", 1)[0]
        assert "download.docker.com/linux/debian/gpg" in block
        assert 'apt_lists_fresh=""' in block, "lists from before the source was added would miss Docker's packages"
        assert self.TEXT.count("download.docker.com/linux/debian/gpg") == 1


class TestTheAptSnapshot:
    """APT_SNAPSHOT pins Debian's archives to snapshot.debian.org at one moment,
    through apt 3's own `APT::Snapshot`, so a release build's packages keep their
    source available. Release builds only; unset on servers and on a user's VM."""

    TEXT = PROVISION.read_text() if PROVISION.exists() else ""

    def _run(self, tmp_path, value: str, conf: Path):
        script = (
            "set -euo pipefail\n"
            'log() { echo "$*"; }\n'
            f"{_provision_function('changed_file')}\n"
            f"{_provision_function('use_apt_snapshot')}\n"
            'use_apt_snapshot "$1" "$2"\n'
        )
        result = subprocess.run(["bash", "-c", script, "_", value, str(conf)],
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        return result

    def test_a_snapshot_id_pins_apt(self, tmp_path):
        conf = tmp_path / "apt.conf.d" / "50istota-snapshot"
        result = self._run(tmp_path, "20261016T000000Z", conf)
        assert conf.read_text() == 'APT::Snapshot "20261016T000000Z";\nAcquire::Check-Valid-Until "false";\n'
        assert "20261016T000000Z" in result.stdout

    def test_unset_removes_the_pin(self, tmp_path):
        conf = tmp_path / "50istota-snapshot"
        conf.write_text('APT::Snapshot "20261016T000000Z";\n')
        self._run(tmp_path, "", conf)
        assert not conf.exists()

    @pytest.mark.parametrize("value", ["latest", "2026-10-16", '20261016T000000Z";\nAPT::Get::AllowUnauthenticated "true'])
    def test_anything_but_a_snapshot_id_is_a_warning_and_changes_nothing(self, tmp_path, value):
        conf = tmp_path / "50istota-snapshot"
        result = self._run(tmp_path, value, conf)
        assert "WARNING" in result.stdout
        assert not conf.exists()

    def test_provision_reads_it_from_host_env_before_any_install(self):
        call = self.TEXT.index('use_apt_snapshot "$(host_env APT_SNAPSHOT)" /etc/apt/apt.conf.d/50istota-snapshot')
        assert call < self.TEXT.index("\napt_install ")


class TestSecurityUpdates:
    """Debian's and Docker's updates through unattended-upgrades, on by default
    on every machine (ISSUE-1439). provision.sh's own function against a stub
    apt, whose configuration is the files in a directory read in name order,
    a later value over an earlier one, as apt reads them."""

    TEXT = PROVISION.read_text() if PROVISION.exists() else ""

    ON = 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n'
    OFF = 'APT::Periodic::Update-Package-Lists "0";\nAPT::Periodic::Unattended-Upgrade "0";\n'
    #: What releases before ISSUE-1439 wrote where INGRESS=local, beside 20auto-upgrades.
    OLD_DOCKER = (
        'Unattended-Upgrade::Origins-Pattern {\n'
        '        "o=Docker,l=Docker CE,a=${distro_codename},c=stable";\n};\n'
    )
    OURS = "00istota-auto-upgrades"
    DOCKER = "51istota-docker-upgrades"
    DEBIAN = "20auto-upgrades"

    @pytest.fixture
    def host(self, tmp_path):
        """A machine: its apt.conf.d, whether unattended-upgrades is there
        (`package`: installed, config-files or nothing), and its timers."""
        bindir, conf = tmp_path / "bin", tmp_path / "apt.conf.d"
        bindir.mkdir()
        conf.mkdir()
        package, timer = tmp_path / "package", tmp_path / "timer"
        package.write_text("")
        timer.write_text("enabled")
        # `apt-config dump --format %v%n KEY`
        _stub(bindir, "apt-config", (
            '[ "$1 $2 $3" = "dump --format %v%n" ] || exit 2\n'
            f'cat {conf}/* 2>/dev/null | sed -n "s/^$4 \\"\\(.*\\)\\";$/\\1/p" | tail -n 1\n'
        ))
        _stub(bindir, "systemctl", (
            '[ "$1" = is-enabled ] || exit 2\n'
            f'state=$(cat {timer}); echo "$state"; [ "$state" = enabled ]\n'
        ))
        _stub(bindir, "dpkg-query", f'[ -s {package} ] || exit 1\ncat {package}\n')
        script = "\n".join([
            "set -euo pipefail",
            'log() { echo "$*"; }', "HOST_ENV=host.env",
            # The package's postinst writes its default where the file is missing.
            f"apt_install() {{ echo \"install $*\"; [ ! -e {tmp_path}/no-candidate ] || return 100; "
            f"[ \"$(cat {package})\" = installed ] || [ -e {conf}/{self.DEBIAN} ] || "
            f"cp {tmp_path}/default {conf}/{self.DEBIAN}; echo installed > {package}; }}",
            *(_provision_function(name) for name in (
                "package_installed", "changed_file", "file_holds", "apt_periodic", "security_updates_refused", "security_updates")),
            'security_updates "$1" "$2"',
        ])
        (tmp_path / "default").write_text(self.ON)

        class Host:
            dir = conf

            def run(self, wanted: str = "") -> str:
                result = subprocess.run(
                    ["bash", "-c", script, "_", wanted, str(conf)], capture_output=True, text=True,
                    timeout=30, env={"PATH": f"{bindir}:{os.environ['PATH']}"})
                assert result.returncode == 0, result.stderr
                return result.stdout

            def files(self) -> dict[str, str]:
                return {p.name: p.read_text() for p in sorted(conf.iterdir())}

            def write(self, name: str, text: str) -> None:
                (conf / name).write_text(text)

            def on(self) -> str:
                return subprocess.run(
                    [str(bindir / "apt-config"), "dump", "--format", "%v%n", "APT::Periodic::Unattended-Upgrade"],
                    capture_output=True, text=True, timeout=30).stdout.strip()

            def set_package(self, state: str) -> None:
                package.write_text(state)

            def set_timer(self, state: str) -> None:
                timer.write_text(state)

            def no_candidate(self) -> None:
                (tmp_path / "no-candidate").touch()

        return Host()

    def test_it_runs_for_every_ingress(self):
        call = 'security_updates "$(host_env SECURITY_UPDATES_ENABLED)" /etc/apt/apt.conf.d'
        assert len(re.findall(rf"^{re.escape(call)}$", self.TEXT, re.M)) == 1, "called once, inside no condition"
        assert "SECURITY_UPDATES_ENABLED" in self.TEXT.split("set -euo pipefail", 1)[0]
        assert "Automatic-Reboot" not in "\n".join(
            line for line in self.TEXT.splitlines() if not line.lstrip().startswith("#"))

    def test_a_bare_machine_gets_the_package_the_switch_and_dockers_origin(self, host):
        out = host.run()
        assert "install unattended-upgrades" in out
        assert host.on() == "1"
        assert set(host.files()) == {self.OURS, self.DEBIAN, self.DOCKER}
        before = host.files()
        host.run()
        assert host.files() == before, "a second run changed something"

    def test_an_image_that_ships_it_on_gets_only_dockers_origin(self, host):
        """Debian's cloud image: the package installed and its default file."""
        host.set_package("installed")
        host.write(self.DEBIAN, self.ON)
        host.run()
        assert set(host.files()) == {self.DEBIAN, self.DOCKER}
        host.run("0")
        assert host.files() == {self.DEBIAN: self.ON}, "what the image had on is not istota's to turn off"

    def test_opting_out_turns_off_what_an_earlier_run_turned_on(self, host):
        host.run()
        host.run("0")
        assert host.on() == "0"
        assert self.DOCKER not in host.files()
        before = host.files()
        host.run("0")
        assert host.files() == before

    def test_opting_back_in_turns_it_on_again(self, host):
        host.run()
        host.run("0")
        host.run("1")
        assert host.on() == "1" and self.DOCKER in host.files()

    def test_opting_out_from_the_start_touches_nothing(self, host):
        assert "install" not in host.run("0")
        assert host.files() == {}

    def test_a_release_that_wrote_debians_file_itself_is_opted_out_too(self, host):
        """Before ISSUE-1439 the local VM's block wrote 20auto-upgrades, so
        beside the Docker file of that release it is istota's."""
        host.set_package("installed")
        host.write(self.DEBIAN, self.ON)
        host.write(self.DOCKER, self.OLD_DOCKER)
        host.run("0")
        assert host.on() == "0"
        assert self.DOCKER not in host.files()

    def test_an_operator_who_turns_it_on_after_opting_out_keeps_it(self, host):
        host.run()
        host.run("0")
        host.write(self.DEBIAN, self.ON)
        out = host.run("0")
        assert host.on() == "1"
        assert "still on" in out

    @pytest.mark.parametrize("name,text", [
        ("20auto-upgrades", OFF),
        ("30local", 'APT::Periodic::Unattended-Upgrade "0";\n'),
        ("99local", 'APT::Periodic::Enable "0";\n'),
        ("99local", 'APT::Periodic::Update-Package-Lists "0";\n'),
    ], ids=["dpkg-reconfigure", "a-file-of-their-own", "enable", "lists"])
    @pytest.mark.parametrize("after_a_run", [False, True])
    def test_an_operators_own_no_is_left_alone(self, host, name, text, after_a_run):
        if after_a_run:
            host.run()
        host.write(name, text)
        before = host.files()
        out = host.run()
        assert "install" not in out
        assert len(out.splitlines()) == 1 and "APT::Periodic::" in out
        assert host.files() == before

    def test_an_opt_out_after_a_no_that_was_lifted_still_turns_it_off(self, host):
        """The switch is the record that istota turned updates on, so a refusal
        in between must not lose it."""
        host.run()
        host.set_timer("disabled")
        host.run()
        host.set_timer("enabled")
        host.run()
        host.run("0")
        assert host.on() == "0"

    def test_a_rollback_to_an_older_release_does_not_undo_an_opt_out(self, host):
        host.run()
        host.run("0")
        host.write(self.DEBIAN, self.ON)
        host.write(self.DOCKER, self.OLD_DOCKER)
        host.run("0")
        assert host.on() == "0" and self.DOCKER not in host.files()

    @pytest.mark.parametrize("shipped", [False, True])
    def test_a_package_the_operator_purged_after_a_run_is_not_put_back(self, host, shipped):
        if shipped:
            host.set_package("installed")
            host.write(self.DEBIAN, self.ON)
        host.run()
        host.set_package("")
        (host.dir / self.DEBIAN).unlink()
        for _ in range(2):
            out = host.run()
            assert "install unattended" not in out and "removed" in out

    @pytest.mark.parametrize("state", ["disabled", "masked"])
    def test_a_timer_the_operator_turned_off_is_a_no(self, host, state):
        host.set_timer(state)
        out = host.run()
        assert "apt-daily" in out and state in out
        assert host.files() == {}

    def test_a_timer_masked_until_the_next_boot_is_not(self, host):
        """Set-up scripts mask it for as long as they run."""
        host.set_timer("masked-runtime")
        host.run()
        assert host.on() == "1"

    def test_a_package_the_operator_removed_is_not_put_back(self, host):
        host.set_package("config-files")
        out = host.run()
        assert "install unattended" not in out and "removed" in out
        assert host.files() == {}

    def test_an_edited_file_of_ours_is_not_overwritten(self, host):
        host.run()
        host.write(self.DOCKER, "// no Docker here\n")
        host.run()
        assert host.files()[self.DOCKER] == "// no Docker here\n"
        host.write(self.OURS, 'APT::Periodic::Unattended-Upgrade "7";\n')
        host.run("0")
        assert host.files()[self.OURS] == 'APT::Periodic::Unattended-Upgrade "7";\n'

    def test_an_install_that_fails_does_not_fail_the_provision(self, host):
        host.no_candidate()
        for _ in range(2):
            assert "WARNING" in host.run(), "the next run did not try again"

    # Docker's dists/trixie/Release, as fetched 2026-10-16: no Codename field,
    # so a pattern on n= (Debian's default form) would match nothing.
    DOCKER_RELEASE = {"o": "Docker", "l": "Docker CE", "a": "trixie", "c": "stable"}

    def test_docker_engine_and_runc_are_upgraded_too(self, host):
        """The offline rule installs Docker once and never upgrades it, and
        Debian's default patterns name only Debian's own origins."""
        host.run()
        block = re.search(r"Unattended-Upgrade::Origins-Pattern \{\n(.*?)\n\};", host.files()[self.DOCKER], re.S)
        assert block
        patterns = re.findall(r'"([^"]+)";', block.group(1))
        assert patterns

        def matches(pattern: str) -> bool:
            fields = dict(part.split("=", 1) for part in pattern.split(","))
            fields = {k: v.replace("${distro_codename}", "trixie") for k, v in fields.items()}
            return all(self.DOCKER_RELEASE.get(k) == v for k, v in fields.items())

        assert any(matches(p) for p in patterns), patterns


class TestAptsLockIsWaitedFor:
    """apt-daily and unattended-upgrades hold apt's locks for minutes at a time.
    apt's own DPkg::Lock::Timeout covers neither the package lists' lock nor
    dpkg and apt-mark, so provision.sh retries each of its commands itself."""

    APT_LOCK = "E: Could not get lock /var/lib/apt/lists/lock. It is held by process 3657 (apt-get)"
    DPKG_LOCK = "dpkg: error: dpkg frontend lock was locked by /usr/bin/python3.13 process with pid 3657"

    def _run(self, tmp_path, message: str, failures: int, timeout: str = "60"):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        calls = tmp_path / "calls"
        calls.touch()
        _stub(bindir, "sleep", "exit 0\n")
        _stub(bindir, "apt-get", (
            f'echo "$*" >> {calls}\n'
            f'[ "$(wc -l < {calls})" -gt {failures} ] || {{ echo "{message}" >&2; exit 100; }}\n'
        ))
        script = "\n".join([
            "set -euo pipefail", 'log() { echo "$*"; }', _provision_function("apt_wait"), "apt_wait apt-get update -qq",
        ])
        result = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, timeout=30,
            env={"PATH": f"{bindir}:{os.environ['PATH']}", "ISTOTA_APT_LOCK_TIMEOUT": timeout})
        return result, len(calls.read_text().splitlines())

    @pytest.mark.parametrize("message", [APT_LOCK, DPKG_LOCK])
    def test_a_held_lock_is_retried_until_it_is_free(self, tmp_path, message):
        result, calls = self._run(tmp_path, message, 3)
        assert result.returncode == 0, result.stderr
        assert calls == 4
        assert result.stdout.count("waiting") == 1

    def test_the_wait_is_bounded(self, tmp_path):
        result, calls = self._run(tmp_path, self.APT_LOCK, 1000, timeout="20")
        assert result.returncode == 100
        assert calls < 10 and self.APT_LOCK in result.stderr

    def test_any_other_failure_is_reported_at_once(self, tmp_path):
        result, calls = self._run(tmp_path, "E: Unable to locate package nope", 1000)
        assert result.returncode == 100 and calls == 1
        assert "Unable to locate package nope" in result.stderr

    def test_every_command_that_takes_a_lock_goes_through_it(self):
        lines = [line.strip() for line in PROVISION.read_text().splitlines() if not line.lstrip().startswith("#")]
        bare = [line for line in lines
                if re.search(r"(^|[;&|(]\s*)(apt-get (update|install)|dpkg -i|apt-mark)\b", line)]
        assert bare == []


class TestUpstreamRclone:
    """The mount runs rclone.org's own build, pinned, never Debian's package (#694).

    Debian links rclone against its own 2016 bazil.org/fuse snapshot, whose
    error path turns any plain errno into EIO, so every xattr call on a file
    in the workspace fails with an I/O error and `shutil.copy2` out of it
    breaks. rclone.org's builds use the 2023 fuse rclone pins, which passes
    the errno through and lets the kernel mark the mount xattr-less."""

    TEXT = PROVISION.read_text() if PROVISION.exists() else ""

    def _run(self, tmp_path, *, installed="rclone v1.60.1-DEV", arch="amd64",
             payload=b"an upstream rclone .deb", sha=None, on_path=None):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        calls = tmp_path / "calls"
        calls.touch()
        source = tmp_path / "payload"
        source.write_bytes(payload)
        # The package's binary lives apart from PATH, as /usr/bin/rclone does
        # behind /usr/local/bin.
        pkgdir = tmp_path / "pkg"
        pkgdir.mkdir()
        package_bin = pkgdir / "rclone"
        if installed is None:
            _stub(pkgdir, "rclone", "exit 127\n")
        else:
            _stub(pkgdir, "rclone", f'[ "$1" = version ] && printf "%s\\n" "{installed}" "- os/version: debian"\n')
        if on_path is not None:
            _stub(bindir, "rclone", f'[ "$1" = version ] && printf "%s\\n" "{on_path}"\n')
        _stub(bindir, "curl", (
            f'echo "curl $*" >> {calls}\n'
            'while [ $# -gt 0 ]; do [ "$1" = -o ] && out="$2"; shift; done\n'
            f'cp {source} "$out"\n'
        ))
        _stub(bindir, "dpkg", (
            f'[ "$1" = --print-architecture ] && {{ echo {arch}; exit 0; }}\n'
            f'echo "dpkg $*" >> {calls}\n'
        ))
        _stub(bindir, "apt-mark", f'echo "apt-mark $*" >> {calls}\n')
        function = re.search(r"^install_rclone\(\) \{.*?^\}", self.TEXT, re.M | re.S)
        assert function, "provision.sh defines install_rclone"
        pinned = re.search(r"^RCLONE_VERSION=(\S+)$", self.TEXT, re.M)
        assert pinned, "provision.sh pins RCLONE_VERSION"
        if sha is None:
            sha = hashlib.sha256(payload).hexdigest()
        script = (
            'set -euo pipefail\n'
            'log() { echo "$*"; }\ndie() { echo "$*" >&2; exit 1; }\n'
            f'RCLONE_VERSION={pinned.group(1)}\n'
            f'RCLONE_SHA256_AMD64={sha}\nRCLONE_SHA256_ARM64={sha}\n'
            f'RCLONE_BIN={package_bin}\n'
            f'{_provision_function("apt_wait")}\n'
            f'{function.group(0)}\n'
            'install_rclone\necho done\n'
        )
        result = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, timeout=30,
            env={"PATH": f"{bindir}:{os.environ['PATH']}", "TMPDIR": str(tmp_path)},
        )
        return result, calls.read_text().splitlines(), pinned.group(1)

    def test_debian_rclone_is_never_installed(self):
        assert not re.search(r"apt_install[^\n]*\brclone\b", self.TEXT)
        assert re.search(r"^\s*apt_install fuse3$", self.TEXT, re.M)
        assert "install_rclone" in self.TEXT.split('if [ "$(host_env STORAGE)" = "nextcloud" ]; then', 1)[1]

    def test_the_pin_carries_a_digest_per_architecture(self):
        for arch in ("AMD64", "ARM64"):
            assert re.search(rf"^RCLONE_SHA256_{arch}=[0-9a-f]{{64}}$", self.TEXT, re.M), arch
        assert re.search(r"^RCLONE_VERSION=\d+\.\d+\.\d+$", self.TEXT, re.M)

    def test_debians_build_is_replaced_and_held(self, tmp_path):
        result, calls, version = self._run(tmp_path)
        assert result.returncode == 0, result.stderr
        # Where mktemp puts the file is the platform's business: macOS's ignores TMPDIR.
        assert (calls[0].startswith("curl -fsSL -o /") and "/rclone.deb " in calls[0]
                and calls[0].endswith(f"https://downloads.rclone.org/v{version}/"
                                      f"rclone-v{version}-linux-amd64.deb"))
        assert calls[1].startswith("dpkg -i ") and calls[1].endswith("rclone.deb")
        assert calls[2] == "apt-mark hold rclone"

    def test_a_missing_rclone_is_installed(self, tmp_path):
        result, calls, _ = self._run(tmp_path, installed=None, arch="arm64")
        assert result.returncode == 0, result.stderr
        assert calls[0].endswith("-linux-arm64.deb")
        assert any(c.startswith("dpkg -i ") for c in calls)

    def test_a_wrong_digest_installs_nothing(self, tmp_path):
        result, calls, _ = self._run(tmp_path, sha="0" * 64)
        assert result.returncode != 0
        assert not any(c.startswith(("dpkg", "apt-mark")) for c in calls)
        assert "done" not in result.stdout

    def test_the_pinned_build_is_left_alone_but_held(self, tmp_path):
        """A run killed between `dpkg -i` and the hold is finished by the next."""
        pinned = re.search(r"^RCLONE_VERSION=(\S+)$", self.TEXT, re.M).group(1)
        result, calls, _ = self._run(tmp_path, installed=f"rclone v{pinned}")
        assert result.returncode == 0, result.stderr
        assert calls == ["apt-mark hold rclone"]

    def test_the_package_binary_is_asked_not_the_one_on_path(self, tmp_path):
        """A host moved from the Ansible role keeps its rclone in /usr/local/bin,
        ahead on PATH. Asking that one reinstalled the package on every run."""
        pinned = re.search(r"^RCLONE_VERSION=(\S+)$", self.TEXT, re.M).group(1)
        result, calls, _ = self._run(tmp_path, installed=f"rclone v{pinned}", on_path="rclone v1.73.0")
        assert result.returncode == 0, result.stderr
        assert calls == ["apt-mark hold rclone"]

    def test_an_unpinned_architecture_is_refused(self, tmp_path):
        result, calls, _ = self._run(tmp_path, arch="riscv64")
        assert result.returncode != 0
        assert calls == []

    def test_a_replaced_binary_restarts_the_mount(self):
        """A running mount keeps the binary it started with, so the fix would
        wait for a reboot. Decided from the running process, not from this
        run, so a re-run after one that died before the restart still does it."""
        assert re.search(
            r'if \[ -n "\$mount_unit_changed" \] \|\| mount_runs_stale_rclone; then\n'
            r'.*\n\s*systemctl restart mount-nextcloud.service', self.TEXT)

    def _stale(self, tmp_path, pid, exe):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _stub(bindir, "systemctl", f'echo {pid}\n')
        _stub(bindir, "readlink", f'[ "$1" = /proc/{pid}/exe ] || exit 1\n'
              + (f'echo "{exe}"\n' if exe is not None else 'exit 1\n'))
        function = re.search(r"^mount_runs_stale_rclone\(\) \{.*?^\}", self.TEXT, re.M | re.S)
        assert function, "provision.sh defines mount_runs_stale_rclone"
        result = subprocess.run(
            ["bash", "-c", f"set -euo pipefail\nRCLONE_BIN=/usr/bin/rclone\n{function.group(0)}\nmount_runs_stale_rclone"],
            env={"PATH": f"{bindir}:{os.environ['PATH']}"}, capture_output=True, text=True,
            timeout=30,
        )
        assert result.returncode in (0, 1), result.stderr
        return result.returncode == 0

    def test_a_mount_on_the_replaced_binary_is_stale(self, tmp_path):
        assert self._stale(tmp_path, 4242, "/usr/bin/rclone (deleted)")

    def test_a_mount_on_the_current_binary_is_not(self, tmp_path):
        assert not self._stale(tmp_path, 4242, "/usr/bin/rclone")

    def test_a_stopped_mount_is_not(self, tmp_path):
        assert not self._stale(tmp_path, 0, None)

    def test_a_vanished_process_is_not(self, tmp_path):
        assert not self._stale(tmp_path, 4242, None)


ROLE_MOUNT_UNIT = """[Unit]
Description=Nextcloud rclone FUSE mount

[Service]
User=assistant
ExecStart=/usr/bin/rclone mount nextcloud: /srv/mount/nextcloud/content
"""


class TestABareMetalInstallOnTheSameHost:
    """An in-place migration provisions the host the old role converged, while
    that install still runs. Its mount-nextcloud.service shares our unit's name
    and path, so provision.sh leaves it alone until the export has disabled it."""

    TEXT = PROVISION.read_text() if PROVISION.exists() else ""

    def _live(self, tmp_path, unit_text, enabled, active):
        units = tmp_path / "units"
        units.mkdir()
        if unit_text is not None:
            (units / "mount-nextcloud.service").write_text(unit_text)
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _stub(bindir, "systemctl", (
            f'case "$1" in is-enabled) exit {0 if enabled else 1} ;;'
            f' is-active) exit {0 if active else 1} ;; esac\nexit 1\n'
        ))
        function = re.search(r"^bare_metal_mount_live\(\) \{.*?^\}", self.TEXT, re.M | re.S)
        assert function, "provision.sh defines bare_metal_mount_live"
        result = subprocess.run(
            ["bash", "-c", f'{function.group(0)}\nbare_metal_mount_live'],
            env={"PATH": f"{bindir}:{os.environ['PATH']}", "UNITS": str(units),
                 "ISTOTA_UID": "10001"},
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode in (0, 1), result.stderr
        return result.returncode == 0

    def test_an_enabled_role_mount_is_live(self, tmp_path):
        assert self._live(tmp_path, ROLE_MOUNT_UNIT, enabled=True, active=False)

    def test_a_running_role_mount_is_live(self, tmp_path):
        assert self._live(tmp_path, ROLE_MOUNT_UNIT, enabled=False, active=True)

    def test_the_role_mount_the_export_disabled_is_taken_over(self, tmp_path):
        assert not self._live(tmp_path, ROLE_MOUNT_UNIT, enabled=False, active=False)

    def test_our_own_mount_is_never_the_old_install(self, tmp_path):
        ours = (HOST / "mount-nextcloud.service").read_text()
        assert not self._live(tmp_path, ours, enabled=True, active=True)

    def test_no_mount_unit_is_nothing_to_leave_alone(self, tmp_path):
        assert not self._live(tmp_path, None, enabled=True, active=True)

    def test_every_change_to_the_mount_waits_for_the_export(self):
        """Installing the unit, creating or chowning the mountpoint, and enabling,
        restarting or disabling the unit each pull the workspace from under the
        old daemon. Each sits behind the one flag."""
        assert 'bare_metal_mount_live && bare_metal_mount=1' in self.TEXT
        assert ('if [ "$unit" = mount-nextcloud.service ] && [ -n "$bare_metal_mount" ]; then'
                in self.TEXT)
        assert '[ -n "$bare_metal_mount" ] || [ -n "$host_folder" ] || install -d -m 0755 "$MOUNT_DIR"' in self.TEXT
        nextcloud = self.TEXT.split('if [ "$(host_env STORAGE)" = "nextcloud" ]; then', 1)[1]
        nextcloud = nextcloud.split("# --- Firewall", 1)[0]
        guarded = nextcloud.split('if [ -n "$bare_metal_mount" ]; then', 1)
        assert len(guarded) == 2, "the nextcloud branch has a bare-metal arm"
        before, after = guarded
        for change in ('chown "$ISTOTA_UID:$ISTOTA_UID" "$MOUNT_DIR"',
                       "systemctl enable --now mount-nextcloud.service",
                       "systemctl restart mount-nextcloud.service",
                       "systemctl disable --now mount-nextcloud.service"):
            assert change not in before, change
        assert ('[ -n "$bare_metal_mount" ] || systemctl disable --now mount-nextcloud.service'
                in after)

    def test_the_mount_user_can_reach_the_mountpoint(self):
        """The role made /srv/mount/nextcloud 0770 root:nextcloud-mount; uid 10001 is
        in no such group, and fusermount refuses a mountpoint its user cannot reach."""
        assert 'chmod o+x "$(dirname "$MOUNT_DIR")"' in self.TEXT


class TestTheMountUploadsBeforeItStops:
    """rclone uploads a closed file some seconds after its last close, and a
    stop inside that window leaves it dirty in the VFS cache, where nothing
    uploads it while the mount stays off. `localize-workspace` writes MOVED.md
    through the mount and then runs provision.sh, which stopped the mount
    within the window (#739)."""

    TEXT = PROVISION.read_text() if PROVISION.exists() else ""
    DIRTY = '{\n\t"Size": 172,\n\t"Dirty": true\n}\n'
    CLEAN = '{\n\t"Size": 172,\n\t"Dirty": false\n}\n'

    def _run(self, tmp_path, *, active=True, uploads_after=None, timeout="5", dav_prefix="Shared Files"):
        """Against the rclone.conf the wizard writes for remote `nextcloud`:
        with a dav_prefix that is an alias of `nextcloud-root:<prefix>`, and
        rclone keeps the cache under the aliased remote's name."""
        stack = tmp_path / "stack"
        stack.mkdir()
        (stack / "rclone.conf").write_text(render_webdav_remote(
            "nextcloud", "https://cloud.example.com", "istota", "x", dav_prefix=dav_prefix))
        cache = tmp_path / "cache"
        if dav_prefix:
            meta = cache / "vfsMeta" / "nextcloud-root" / dav_prefix / "Users" / "alice" / "istota"
        else:
            meta = cache / "vfsMeta" / "nextcloud" / "Users" / "alice" / "istota"
        meta.mkdir(parents=True)
        (meta / "MOVED.md").write_text(self.DIRTY)
        bindir = tmp_path / "bin"
        bindir.mkdir()
        sleeps = tmp_path / "sleeps"
        _stub(bindir, "systemctl", f'[ "$1" = is-active ] && exit {0 if active else 3}\nexit 0\n')
        # Stands in for rclone: the upload lands while the caller sleeps.
        _stub(bindir, "sleep", (
            f'echo "$1" >> "{sleeps}"\n'
            f'n=$(wc -l < "{sleeps}")\n'
            f'[ "{uploads_after or 0}" -gt 0 ] && [ "$n" -ge "{uploads_after or 0}" ] '
            f"&& printf '%s' '{self.CLEAN}' > \"{meta / 'MOVED.md'}\"\n"
            "exit 0\n"
        ))
        cache_line = re.search(r"^RCLONE_CACHE=.*$", self.TEXT, re.M)
        assert cache_line, "provision.sh names the rclone cache"
        functions = [cache_line.group(0)]
        for name in ("mount_cache_name", "mount_pending_uploads", "wait_for_mount_uploads"):
            found = re.search(rf"^{name}\(\) \{{.*?^\}}", self.TEXT, re.M | re.S)
            assert found, f"provision.sh defines {name}"
            functions.append(found.group(0))
        script = ('set -euo pipefail\nlog() { echo "$*"; }\n'
                  'host_env() { [ "$1" = RCLONE_REMOTE ] && echo nextcloud; }\n'
                  + "\n".join(functions) + "\nwait_for_mount_uploads\n")
        result = subprocess.run(
            ["bash", "-c", script],
            env={"PATH": f"{bindir}:{os.environ['PATH']}", "STACK": str(stack),
                 "ISTOTA_RCLONE_CACHE_DIR": str(cache),
                 "ISTOTA_RCLONE_UPLOAD_TIMEOUT": timeout},
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        slept = len(sleeps.read_text().splitlines()) if sleeps.exists() else 0
        return result, slept, meta / "MOVED.md"

    def test_a_dirty_note_is_uploaded_before_the_mount_stops(self, tmp_path):
        result, slept, note = self._run(tmp_path, uploads_after=2)
        assert slept == 2, result.stdout
        assert note.read_text() == self.CLEAN

    def test_without_a_dav_prefix_the_cache_is_the_remotes_own(self, tmp_path):
        result, slept, note = self._run(tmp_path, uploads_after=2, dav_prefix="")
        assert slept == 2, result.stdout
        assert note.read_text() == self.CLEAN

    def test_an_upload_that_never_lands_is_named_and_does_not_hold_provision(self, tmp_path):
        result, slept, note = self._run(tmp_path, timeout="3")
        assert slept == 3
        assert "1 file(s)" in result.stdout and "not uploaded" in result.stdout, result.stdout
        assert "nextcloud-root/Shared Files/Users/alice/istota/MOVED.md" in result.stdout, result.stdout
        assert note.read_text() == self.DIRTY

    def test_a_timeout_that_is_not_a_number_is_the_default(self, tmp_path):
        """`[ -ge ]` on "2m" fails inside the `if`, where set -e does not
        reach, and the loop never ended."""
        _, slept, _ = self._run(tmp_path, uploads_after=1, timeout="2m")
        assert slept == 1

    def test_a_stopped_mount_has_nothing_to_wait_for(self, tmp_path):
        _, slept, _ = self._run(tmp_path, active=False)
        assert slept == 0

    def test_another_remotes_leftovers_are_not_waited_on(self, tmp_path):
        """A mount from an earlier mode used another remote; its cache is never
        uploaded by this one, so waiting on it would always time out."""
        stale = tmp_path / "cache" / "vfsMeta" / "ncroot" / "old.md"
        stale.parent.mkdir(parents=True)
        stale.write_text(self.DIRTY)
        _, slept, _ = self._run(tmp_path, uploads_after=1)
        assert slept == 1

    def test_the_wait_comes_before_the_stop(self):
        local = self.TEXT.split('if [ "$(host_env STORAGE)" = "nextcloud" ]; then', 1)[1]
        local = local.split("# --- Firewall", 1)[0].split("\nelse\n", 1)[1]
        wait = '[ -n "$bare_metal_mount" ] || wait_for_mount_uploads'
        stop = '[ -n "$bare_metal_mount" ] || systemctl disable --now mount-nextcloud.service'
        assert wait in local and stop in local
        assert local.index(wait) < local.index(stop)

    def test_the_cache_is_the_units(self):
        unit = (HOST / "mount-nextcloud.service").read_text()
        cache = re.search(r"--cache-dir (\S+)", unit).group(1)
        assert f'RCLONE_CACHE="${{ISTOTA_RCLONE_CACHE_DIR:-{cache}}}"' in self.TEXT

    def test_dirty_reads_as_the_bare_metal_export_reads_it(self):
        """export-bare-metal.sh runs alone on the old host and cannot source a
        shared file; the two copies of the pattern are held equal here."""
        pattern = "'\"Dirty\"[[:space:]]*:[[:space:]]*true'"
        assert pattern in (HOST / "export-bare-metal.sh").read_text()
        assert pattern in self.TEXT


class TestTheSelfSignedCertificate:
    """Proxied mode with TLS_CERT_SOURCE=self-signed: a certificate the reverse
    proxy pins, made once on the VM and never replaced, since a new one breaks
    the pin."""

    TEXT = PROVISION.read_text() if PROVISION.exists() else ""

    def _run(self, certs, domain="istota.example.com", addr="10.0.0.5"):
        function = re.search(r"^ensure_self_signed_cert\(\) \{.*?^\}", self.TEXT, re.M | re.S)
        assert function, "provision.sh defines ensure_self_signed_cert"
        return subprocess.run(
            ["bash", "-c", f'log() {{ echo "$*"; }}\n{function.group(0)}\n'
                           f'ensure_self_signed_cert "{certs}" "{domain}" "{addr}"'],
            capture_output=True, text=True, timeout=60,
        )

    def _x509(self, cert, *args):
        return subprocess.run(["openssl", "x509", "-in", str(cert), "-noout", *args],
                              capture_output=True, text=True, check=True).stdout

    @pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")
    def test_it_names_the_host_and_the_listen_address_and_keeps_the_key_private(self, tmp_path):
        result = self._run(tmp_path)
        assert result.returncode == 0, result.stderr
        cert, key = tmp_path / "fullchain.pem", tmp_path / "privkey.pem"
        names = self._x509(cert, "-ext", "subjectAltName")
        assert "DNS:istota.example.com" in names and "IP Address:10.0.0.5" in names
        assert key.stat().st_mode & 0o777 == 0o600
        fingerprint = self._x509(cert, "-fingerprint", "-sha256").split("=", 1)[1].strip()
        assert fingerprint in result.stdout

    @pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")
    def test_an_existing_certificate_is_never_replaced(self, tmp_path):
        assert self._run(tmp_path).returncode == 0
        before = (tmp_path / "fullchain.pem").read_bytes()
        assert self._run(tmp_path, domain="other.example.com").returncode == 0
        assert (tmp_path / "fullchain.pem").read_bytes() == before

    def test_provision_makes_it_only_for_proxied_self_signed(self):
        assert 'if [ "$(host_env INGRESS)" = "proxied" ] && [ "$(host_env TLS_CERT_SOURCE)" = "self-signed" ]; then' in self.TEXT


STACK_DIR = "/srv/app/istota"
MOUNT_DIR = "/srv/mount/nextcloud/content"
RC_DIR = f"{STACK_DIR}/rclone-rc"
RC_ENV = f"{STACK_DIR}/rclone-rc.env"


def _unit_lines(path: Path, key: str) -> list[str]:
    """Every value of a key that may repeat, which configparser collapses."""
    return [line.split("=", 1)[1] for line in path.read_text().splitlines()
            if line.startswith(f"{key}=")]


class TestTheContainersTrustStore:
    """#1380: host.env's SSL_CERT_FILE and SSL_CERT_DIR are container paths. rclone
    and docker, both Go, would read them on the host and trust nothing."""

    def test_no_unit_that_reads_host_env_passes_them_on(self):
        units = [path for path in sorted(HOST.glob("*.service"))
                 if "-/srv/app/istota/host.env" in _unit_lines(path, "EnvironmentFile")]
        assert HOST / "mount-nextcloud.service" in units
        for path in units:
            assert _unit_lines(path, "UnsetEnvironment") == ["SSL_CERT_FILE SSL_CERT_DIR"], path.name


class TestTheMountsRemoteControl:
    """#939: the mount's directory cache is long because the tree watcher tells
    rclone what changed, over an rc on a Unix socket with a password."""

    UNIT = HOST / "mount-nextcloud.service"
    TEXT = PROVISION.read_text() if PROVISION.exists() else ""

    def _exec_start(self) -> str:
        return _unit(self.UNIT)["Service"]["ExecStart"]

    def test_the_dir_cache_time_is_the_watchers(self):
        from istota.nextcloud import tree_watch

        flags = self._exec_start().split()
        value = flags[flags.index("--dir-cache-time") + 1]
        assert value == f"{tree_watch.DIR_CACHE_SECONDS // 60}m"

    def test_poll_interval_is_gone_and_the_vfs_cache_stays_full(self):
        flags = self._exec_start().split()
        assert "--poll-interval" not in flags
        assert flags[flags.index("--vfs-cache-mode") + 1] == "full"

    def test_the_rc_listens_on_the_socket_the_daemon_is_given(self):
        from istota.nextcloud import rclone_rc

        flags = self._exec_start().split()
        assert "--rc" in flags
        assert flags[flags.index("--rc-addr") + 1] == f"unix://{RC_DIR}/rc.sock"
        assert rclone_rc.RC_SOCKET.name == "rc.sock"
        for flag in ("--rc-no-auth", "--rc-serve", "--rc-web-gui", "--rc-user", "--rc-pass"):
            assert flag not in flags, flag

    def test_the_password_comes_from_a_file_the_unit_requires(self):
        """`EnvironmentFile=` with no `-`: a missing file fails the unit rather
        than starting an rc with no password."""
        assert RC_ENV in _unit_lines(self.UNIT, "EnvironmentFile")
        assert f"-{RC_ENV}" not in _unit_lines(self.UNIT, "EnvironmentFile")

    def test_a_stale_socket_is_removed_before_rclone_starts(self):
        assert f"-/bin/rm -f {RC_DIR}/rc.sock" in _unit_lines(self.UNIT, "ExecStartPre")

    def _ensure(self, tmp_path, existing: str | None = None):
        function = re.search(r"^ensure_rclone_rc\(\) \{.*?^\}", self.TEXT, re.M | re.S)
        assert function, "provision.sh defines ensure_rclone_rc"
        bindir = tmp_path / "bin"
        bindir.mkdir()
        calls = tmp_path / "calls"
        _stub(bindir, "chown", f'echo "chown $*" >> {calls}\n')
        # POSIX, not `${@: -1}`: the stub is /bin/sh, which is dash on Debian.
        _stub(bindir, "install", f'echo "install $*" >> {calls}\nfor last; do :; done\nmkdir -p "$last"\n')
        env_file = tmp_path / "rclone-rc.env"
        if existing is not None:
            env_file.write_text(existing)
        result = subprocess.run(
            ["bash", "-c", f"set -euo pipefail\nISTOTA_UID=10001\n"
             f"RCLONE_RC_DIR={tmp_path / 'rclone-rc'}\nRCLONE_RC_ENV={env_file}\n"
             f"{function.group(0)}\nensure_rclone_rc"],
            env={"PATH": f"{bindir}:{os.environ['PATH']}"}, capture_output=True, text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip(), env_file, calls.read_text().splitlines()

    def test_provision_writes_a_password_once(self, tmp_path):
        said, env_file, calls = self._ensure(tmp_path)
        assert said == "new"
        lines = env_file.read_text().splitlines()
        assert lines[0] == "RCLONE_RC_USER=istota"
        assert re.fullmatch(r"RCLONE_RC_PASS=[0-9a-f]{64}", lines[1])
        assert oct(env_file.stat().st_mode & 0o777) == "0o640"
        assert f"chown root:10001 {env_file}" in calls
        assert any(c.startswith("install -d -m 0700 -o 10001 -g 10001") for c in calls)

        again, second, _calls = self._rerun(tmp_path, env_file)
        assert again == ""
        assert second.read_text() == env_file.read_text()

    def _rerun(self, tmp_path, env_file):
        second = tmp_path / "second"
        second.mkdir()
        return self._ensure(second, existing=env_file.read_text())

    def test_a_file_without_a_password_is_replaced(self, tmp_path):
        said, env_file, _calls = self._ensure(tmp_path, existing="RCLONE_RC_USER=istota\n")
        assert said == "new"
        assert "RCLONE_RC_PASS=" in env_file.read_text()

    def test_provision_runs_it_for_the_nextcloud_mount_and_restarts_on_a_new_password(self):
        block = self.TEXT.split('if [ "$(host_env STORAGE)" = "nextcloud" ]; then', 1)[1]
        block = block.split("\nelse\n", 1)[0]
        assert '[ -z "$(ensure_rclone_rc)" ] || mount_unit_changed=1' in block
        assert block.index("ensure_rclone_rc") < block.index("systemctl enable --now mount-nextcloud.service")


class TestTheHostLayout:
    """The estate's layout: the stack under /srv/app/istota, and the Nextcloud
    mount at the path the bare-metal installs already use, outside the stack."""

    def test_provision_defaults_to_the_estate_paths(self):
        text = PROVISION.read_text()
        assert f'STACK="${{ISTOTA_STACK_DIR:-{STACK_DIR}}}"' in text
        assert 'MOUNT_DIR="${ISTOTA_MOUNT_DIR:-$(mount_dir_for_storage "$(host_env STORAGE)")}"' in text
        rule = re.search(r"^mount_dir_for_storage\(\) \{.*?^\}", text, re.M | re.S).group(0)
        result = subprocess.run(["bash", "-c", f"{rule}\nmount_dir_for_storage ''"],
                                capture_output=True, text=True, timeout=30)
        assert result.stdout.strip() == MOUNT_DIR
        assert '"${STACK}/mount"' not in text

    def test_istota_stack_defaults_to_the_estate_paths(self):
        result = subprocess.run(
            ["bash", "-c", f'source "{HOST / "istota-stack"}"; echo "$STACK"; echo "$MOUNT_DIR"'],
            capture_output=True, text=True, timeout=30,
            env={"PATH": os.environ["PATH"]},
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [STACK_DIR, MOUNT_DIR]

    def test_the_mount_unit_mounts_the_estate_path(self):
        service = _unit(HOST / "mount-nextcloud.service")["Service"]
        assert _unit_lines(HOST / "mount-nextcloud.service", "ExecStartPre")[0] == (
            f"-/bin/fusermount3 -uz {MOUNT_DIR}")
        assert service["ExecStart"].split()[-1] == MOUNT_DIR
        assert service["ExecStop"] == f"/bin/fusermount3 -u {MOUNT_DIR}"
        assert f"--config {STACK_DIR}/rclone.conf" in service["ExecStart"]

    @pytest.mark.parametrize("unit", sorted(p.name for p in HOST.glob("*.service")))
    def test_every_unit_reads_the_stacks_host_env(self, unit):
        files = _unit_lines(HOST / unit, "EnvironmentFile")
        if files:
            assert f"-{STACK_DIR}/host.env" in files
            # The mount's rc password is the one other file, and only there.
            assert set(files) - {f"-{STACK_DIR}/host.env"} <= (
                {RC_ENV} if unit == "mount-nextcloud.service" else set())


def _functions_setting(tree, name: str):
    import ast

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        names = set()
        for inner in ast.walk(node):
            if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                names.add(inner.value)
            elif isinstance(inner, ast.keyword) and inner.arg:
                names.add(inner.arg)
        if name in names:
            yield node, names


def test_no_test_runs_a_host_script_against_the_real_mount_path():
    """provision.sh and `istota-stack setup` create the mount directory, which
    is outside the stack directory. A test that points the stack at a temporary
    directory must point the mount there too, or it creates /srv/mount/... on
    the machine running the suite (or fails to, as a user). The vm tier runs on
    its own VM and wants the real paths."""
    import ast

    offenders = []
    for path in sorted((REPO / "tests").rglob("*.py")):
        if "vm" in path.relative_to(REPO / "tests").parts[:1]:
            continue
        tree = ast.parse(path.read_text())
        for func, names in _functions_setting(tree, "ISTOTA_STACK_DIR"):
            if "ISTOTA_MOUNT_DIR" not in names:
                offenders.append(f"{path.relative_to(REPO)}:{func.lineno} {func.name}")
    assert offenders == [], f"sets ISTOTA_STACK_DIR without ISTOTA_MOUNT_DIR: {offenders}"


class TestTheStackUnit:
    def test_it_runs_istota_stack(self):
        unit = _unit(HOST / "istota-stack.service")
        assert unit["Service"]["ExecStart"] == "/usr/local/sbin/istota-stack up"
        assert unit["Service"]["ExecStop"] == "/usr/local/sbin/istota-stack down"
        assert unit["Service"]["Type"] == "oneshot"
        assert "docker.service" in unit["Unit"]["Requires"]

    def test_down_outwaits_the_stack_lock(self):
        """`down` waits up to STACK_LOCK_WAIT for the lock (a config apply may be
        building an image); systemd's default 90 s stop timeout would kill it
        first, rather than letting it fail naming the holder."""
        unit = _unit(HOST / "istota-stack.service")
        wait = int(re.search(r'^STACK_LOCK_WAIT="\$\{ISTOTA_STACK_LOCK_WAIT:-(\d+)\}"$',
                             (HOST / "istota-stack").read_text(), re.M).group(1))
        minutes = re.fullmatch(r"(\d+)min", unit["Service"]["TimeoutStopSec"])
        assert int(minutes.group(1)) * 60 > wait


class TestTheConfigApplier:
    """The web config editor's host half: the web writes a request id to
    `requests/config-apply`; a path unit on that file, and a five-minute timer
    as a backstop, start one oneshot service running `istota-stack config-apply`."""

    PATH_UNIT = HOST / "istota-config-apply.path"
    SERVICE = HOST / "istota-config-apply.service"
    TIMER = HOST / "istota-config-apply.timer"
    TEXT = PROVISION.read_text() if PROVISION.exists() else ""

    def test_the_path_unit_watches_the_trigger_the_web_writes(self):
        from istota.config_editor import applier

        unit = _unit(self.PATH_UNIT)
        assert unit["Path"]["PathModified"] == f"{STACK_DIR}/requests/config-apply"
        assert unit["Path"]["Unit"] == "istota-config-apply.service"
        assert unit["Install"]["WantedBy"] == "paths.target"
        # The compose override binds the host directory where the web looks.
        assert applier.DEFAULT_REQUESTS_DIR == "/data/requests"

    def test_the_service_runs_config_apply_once_after_the_stack(self):
        unit = _unit(self.SERVICE)
        assert unit["Service"]["Type"] == "oneshot"
        assert unit["Service"]["ExecStart"] == "/usr/local/sbin/istota-stack config-apply"
        assert "istota-stack.service" in unit["Unit"]["After"]
        assert "docker.service" in unit["Unit"]["Requires"]
        assert "RemainAfterExit" not in unit["Service"], "a oneshot that stays active never runs again"
        assert "Install" not in unit, "started by the path unit and the timer, never enabled itself"

    def test_the_timer_is_a_five_minute_backstop(self):
        unit = _unit(self.TIMER)
        assert unit["Timer"]["OnBootSec"] == "5min"
        assert unit["Timer"]["OnUnitActiveSec"] == "5min"
        assert unit["Timer"]["Unit"] == "istota-config-apply.service"
        assert unit["Install"]["WantedBy"] == "timers.target"

    def test_provision_installs_all_three_and_enables_the_two_triggers(self):
        loop = self.TEXT.split("for unit in istota-stack.service", 1)[1].split("; do", 1)[0]
        for name in ("istota-config-apply.service", "istota-config-apply.path", "istota-config-apply.timer"):
            assert name in loop, name
        assert re.search(
            r"^systemctl enable --now istota-config-apply\.path istota-config-apply\.timer\b",
            self.TEXT, re.M)
        # Enabled after the units are installed and systemd has read them.
        assert self.TEXT.index("systemctl enable --now istota-config-apply.path") > self.TEXT.index(
            'install -m 0644 "${HERE}/${unit}" "${UNITS}/${unit}"')

    def test_provision_makes_the_requests_directory_uid_10001s(self):
        assert ('install -d -m 0700 -o "$ISTOTA_UID" -g "$ISTOTA_UID" "${STACK}/requests"'
                in self.TEXT)


class TestTheVpnWatch:
    """Once a minute, `istota-stack vpn watch`."""

    TEXT = PROVISION.read_text() if PROVISION.exists() else ""

    def test_the_service_runs_one_check(self):
        unit = _unit(HOST / "istota-vpn-watch.service")
        assert unit["Service"]["Type"] == "oneshot"
        assert unit["Service"]["ExecStart"] == "/usr/local/sbin/istota-stack vpn watch"
        assert "istota-stack.service" in unit["Unit"]["After"]
        assert "docker.service" in unit["Unit"]["Requires"]
        assert "RemainAfterExit" not in unit["Service"] and "Install" not in unit

    def test_it_ends_before_a_verb_waiting_for_the_lock_gives_up(self):
        wait = int(re.search(r'^STACK_LOCK_WAIT="\$\{ISTOTA_STACK_LOCK_WAIT:-(\d+)\}"$',
                             (HOST / "istota-stack").read_text(), re.M).group(1))
        minutes = re.fullmatch(r"(\d+)min", _unit(HOST / "istota-vpn-watch.service")["Service"]["TimeoutStartSec"])
        assert int(minutes.group(1)) * 60 < wait

    def test_a_release_without_the_verb_does_not_run_it(self):
        """A rollback leaves the unit installed beside an istota-stack that has no `vpn watch`."""
        condition = _unit(HOST / "istota-vpn-watch.service")["Unit"]["ConditionPathExists"]
        assert condition == f"{STACK_DIR}/src/host/istota-vpn-watch.service"

    def test_the_timer_runs_every_minute(self):
        unit = _unit(HOST / "istota-vpn-watch.timer")
        assert re.fullmatch(r"\*-\*-\* \*:\*:\d\d", unit["Timer"]["OnCalendar"])
        assert unit["Install"]["WantedBy"] == "timers.target"

    def test_provision_installs_both_and_enables_the_timer(self):
        loop = self.TEXT.split("for unit in istota-stack.service", 1)[1].split("; do", 1)[0]
        assert "istota-vpn-watch.service" in loop and "istota-vpn-watch.timer" in loop
        enable = re.search(r"^systemctl enable --now istota-vpn-watch\.timer\b", self.TEXT, re.M)
        assert enable and enable.start() > self.TEXT.rindex("systemctl daemon-reload")


def test_provision_makes_the_vpn_state_directory_roots():
    """Read by 10001 and by the browser's own uid; written by root alone."""
    layout = PROVISION.read_text().split("# --- /srv/app/istota ---", 1)[1].split("\n# ---", 1)[0]
    assert '\ninstall -d -m 0755 -o root -g root "${STACK}/vpn"\n' in layout


class TestThePluginsLayout:
    """Skill plugins (spec: external-skill-packages, Stage 5): `plugins/src/`
    holds wheels only root writes, since root hashes them; `plugins/installed/`
    is written by `istota-stack plugins sync`'s one-shot alone, as uid 10001.
    The lines are run against a stub `install` that records its arguments."""

    TEXT = PROVISION.read_text() if PROVISION.exists() else ""

    def _made(self, tmp_path) -> dict[str, str]:
        lines = [line for line in self.TEXT.splitlines()
                 if line.startswith("install ") and '"${STACK}/plugins' in line]
        assert lines, "provision.sh makes no plugins directory"
        bindir = tmp_path / "bin"
        bindir.mkdir()
        calls = tmp_path / "calls"
        _stub(bindir, "install", f'echo "$*" >> {calls}\n')
        result = subprocess.run(
            ["bash", "-c", "set -euo pipefail\nISTOTA_UID=10001\nSTACK=/stack\n" + "\n".join(lines)],
            env={"PATH": f"{bindir}:{os.environ['PATH']}"}, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        made = {}
        for call in calls.read_text().splitlines():
            words = call.split()
            options = " ".join(word for word in words if not word.startswith("/stack/"))
            for path in (word for word in words if word.startswith("/stack/")):
                made[path.removeprefix("/stack/")] = options
        return made

    def test_the_three_directories_with_their_owners_and_modes(self, tmp_path):
        assert self._made(tmp_path) == {
            "plugins": "-d -m 0755 -o root -g root",
            "plugins/src": "-d -m 0755 -o root -g root",
            "plugins/installed": "-d -m 0755 -o 10001 -g 10001",
        }

    def test_they_are_made_beside_the_rest_of_the_layout(self):
        layout = self.TEXT.split("# --- /srv/app/istota ---", 1)[1].split("\n# ---", 1)[0]
        assert '"${STACK}/plugins/installed"' in layout

    def test_the_parent_comes_before_its_children(self):
        assert self.TEXT.index('"${STACK}/plugins" ') < self.TEXT.index('"${STACK}/plugins/installed"')


class TestTheSetupUnit:
    """`istota-setup.service` is how an unattended bootstrap starts the web
    setup: installed by provision.sh, started once by cloud-init, never enabled."""

    UNIT = HOST / "istota-setup.service"

    def test_it_runs_the_web_setup_until_a_person_finishes_it(self):
        unit = _unit(self.UNIT)
        assert unit["Service"]["Type"] == "exec"
        assert unit["Service"]["ExecStart"] == "/usr/local/sbin/istota-stack setup --web"
        assert unit["Service"]["TimeoutStartSec"] == "infinity"
        assert "docker.service" in unit["Unit"]["Requires"]

    def test_it_never_starts_over_a_config(self):
        unit = _unit(self.UNIT)
        assert unit["Unit"]["ConditionPathExists"] == f"!{STACK_DIR}/config/config.toml"

    def test_it_cannot_be_enabled(self):
        assert "Install" not in _unit(self.UNIT)

    def test_provision_installs_it_and_never_enables_or_starts_it(self):
        text = PROVISION.read_text()
        loop = re.search(r"^for unit in istota-stack\.service .*?; do$", text, re.M | re.S)
        assert loop and "istota-setup.service" in loop.group(0)
        assert not re.search(r"systemctl [^\n]*istota-setup", text)

    def test_cloud_init_starts_it_after_the_first_build_and_prints_its_code(self):
        doc = yaml.safe_load((HOST / "cloud-init.yaml").read_text())
        script = next(f["content"] for f in doc["write_files"] if f["path"] == "/root/istota-bootstrap.sh")
        provision = script.index('"${SRC}/host/provision.sh"')
        update = script.index('/usr/local/sbin/istota-stack update "$TAG"')
        start = script.index("systemctl start istota-setup.service")
        printed = script.index("/usr/local/sbin/istota-stack setup-code")
        assert provision < update < start < printed

    def test_the_lima_template_points_at_the_local_web_setup(self):
        text = (HOST / "lima" / "istota.yaml").read_text()
        assert "limactl shell istota sudo istota-stack setup --web --local" in text
        # The setup page's default publish, 127.0.0.1:8080, is what Lima forwards.
        forward = yaml.safe_load(text)["portForwards"][0]
        assert (forward["guestIP"], forward["guestPort"], forward["hostPort"]) == ("127.0.0.1", 8080, 8080)


class TestCertbot:
    def _run(self, tmp_path: Path, **env: str) -> subprocess.CompletedProcess:
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _stub(bindir, "certbot", f'printf "%s\\n" "$@" > {tmp_path / "args"}\n')
        return subprocess.run(
            ["bash", str(HOST / "istota-certbot")], capture_output=True, text=True, timeout=30,
            env=dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}",
                     ISTOTA_STACK_DIR="/srv/app/istota",
                     ISTOTA_MOUNT_DIR=str(tmp_path / "mount"), **env),
        )

    def test_webroot_issuance_with_the_restart_hook(self, tmp_path):
        result = self._run(tmp_path, INGRESS="direct", TLS_CERT_SOURCE="acme",
                           DOMAIN="bot.example.com", ACME_SERVER="https://pebble:14000/dir")
        assert result.returncode == 0, result.stderr
        args = (tmp_path / "args").read_text().splitlines()
        assert args[0] == "certonly" and "--webroot" in args
        assert args[args.index("-w") + 1] == "/srv/app/istota/acme"
        assert args[args.index("--config-dir") + 1] == "/srv/app/istota/letsencrypt"
        assert args[args.index("--deploy-hook") + 1].endswith("compose restart nginx")
        assert args[args.index("--server") + 1] == "https://pebble:14000/dir"
        assert "--register-unsafely-without-email" in args

    def test_nothing_happens_outside_direct_acme(self, tmp_path):
        assert self._run(tmp_path, INGRESS="proxied", TLS_CERT_SOURCE="files").returncode == 0
        assert not (tmp_path / "args").exists()

    def test_the_timer_runs_twice_a_day(self):
        timer = _unit(HOST / "istota-certbot.timer")
        assert timer["Timer"]["OnCalendar"] == "*-*-* 00,12:00:00"


INSTALL_SH = REPO / "install.sh"


def _install_helpers(script: str) -> str:
    """install.sh's output helpers (info, die, section, ...), up to its flag parsing."""
    return script[script.index("_BOLD="):script.index('\nMODE="server"\n')]


def _install_function(name: str) -> str:
    script = INSTALL_SH.read_text()
    start = script.index(f"\n{name}() {{\n") + 1
    return script[start:script.index("\n}\n", start) + 3]


def _run_server_setup(tmp_path: Path, *, terminal: bool, setup_code_fails: int = 0,
                      configured: bool = False, unit_active: bool = True,
                      ) -> tuple[subprocess.CompletedProcess, str]:
    """Run install.sh's setup step, the part after the build, against stub
    `systemctl`, `istota-stack` and `sleep`. The rest of `run_server` needs
    root and Debian; this is the part that decides which setup runs."""
    script = INSTALL_SH.read_text()
    helpers = _install_helpers(script)
    setup = script[script.index("# --- server setup ---"):script.index("# --- end server setup ---")]
    stack = tmp_path / "stack"
    (stack / "config").mkdir(parents=True)
    if configured:
        (stack / "config" / "config.toml").write_text("")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls"
    log.write_text("")
    count = tmp_path / "count"
    _stub(bindir, "systemctl", f"""echo "systemctl $*" >> "{log}"
[ "$1" = is-active ] && exit {0 if unit_active else 3}
exit 0
""")
    _stub(bindir, "sleep", "exit 0\n")
    _stub(bindir, "istota-stack", f"""echo "istota-stack $*" >> "{log}"
[ "$1" = setup-code ] || exit 0
n=$(cat "{count}" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "{count}"
if [ "$n" -le {setup_code_fails} ]; then echo "no setup in progress" >&2; exit 1; fi
printf 'Open this address in your browser to set up Istota:\\n\\n  https://192.0.2.1/istota/setup#code=TEST\\n\\nSHA-256 fingerprint: AA:BB\\n'
""")
    program = "\n".join([
        "set -euo pipefail",
        helpers,
        _install_function("reattach_tty_if_needed"),
        f'STACK="{stack}"; SRC="{stack}/src"; RELEASE_TAG=v1',
        f"SETUP_IN_TERMINAL={'true' if terminal else 'false'}",
        setup,
        "server_setup",
    ])
    result = subprocess.run(
        ["bash", "-c", program], capture_output=True, text=True, timeout=30,
        stdin=subprocess.DEVNULL, start_new_session=True,
        env={"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(tmp_path)},
    )
    return result, log.read_text()


def _run_installer_offline(*args: str) -> subprocess.CompletedProcess:
    """Run the root installer for a test that expects a refusal or an early
    stop. A regression that lets it through must not reach the developer's
    own home, tools or terminal, so it gets an empty HOME, a PATH without
    ~/.local/bin or uv, and no controlling tty."""
    with tempfile.TemporaryDirectory() as home:
        return subprocess.run(
            ["bash", str(REPO / "install.sh"), *args],
            capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
            env={"HOME": home, "PATH": "/usr/bin:/bin"}, start_new_session=True,
        )


def _first_boot_script(copy: str) -> str:
    """The text of one of the three scripts that carry the release tags section."""
    if copy == "cloud-init":
        return _bootstrap_script()
    if copy == "install.sh":
        return INSTALL_SH.read_text()
    (entry,) = yaml.safe_load((HOST / "lima" / "istota.yaml").read_text())["provision"]
    return entry["script"]


class TestBootstrapFiles:
    def test_cloud_init_verifies_the_tag_before_running_anything(self):
        doc = yaml.safe_load((HOST / "cloud-init.yaml").read_text())
        script = next(f["content"] for f in doc["write_files"] if f["path"] == "/root/istota-bootstrap.sh")
        verify = script.index("verify-tag")
        assert script.index("host/provision.sh") > verify
        assert "GIT_CONFIG_GLOBAL=/dev/null" in script
        assert doc["runcmd"] == [["bash", "/root/istota-bootstrap.sh"]]

    def test_cloud_init_verifies_the_tag_with_istota_stacks_own_code(self):
        """The bootstrap runs before any verified code exists, so it cannot
        source istota-stack from the checkout it is about to verify; it carries
        a copy instead. istota-stack's is authoritative (row 13's refusals are
        held against it in tests/test_istota_stack.py), and this holds the copy
        to it byte for byte: the hand-written one had lost the tag-name check
        (a moved ref downgrades the first provision) and the X.509 override."""
        stack = (HOST / "istota-stack").read_text()
        start = stack.index("# --- release tags ---")
        end = stack.index("# --- builds and images ---")
        section = stack[start:end].rstrip() + "\n"
        doc = yaml.safe_load((HOST / "cloud-init.yaml").read_text())
        script = next(f["content"] for f in doc["write_files"] if f["path"] == "/root/istota-bootstrap.sh")

        assert section in script
        assert 'object="$(verify_and_rotate_release_tag "$TAG")"' in script
        assert 'checkout --quiet --detach "${object}^{commit}"' in script
        assert script.index('verify_and_rotate_release_tag "$TAG"') < script.index('"${SRC}/host/provision.sh"')

    @pytest.mark.parametrize("copy", ["cloud-init", "install.sh", "lima"])
    def test_each_copy_follows_a_rotation_before_provision_runs(self, copy):
        """Every first-boot copy verifies through the rotation walk, so an old
        installer or cloud-init file still installs a release signed by the
        key its own key rotated to, and provision.sh then reads the adopted
        key from host.env. The section is the only place left that calls
        verify_release_tag."""
        stack = (HOST / "istota-stack").read_text()
        section = stack[stack.index("# --- release tags ---"):stack.index("# --- builds and images ---")].rstrip() + "\n"
        script = _first_boot_script(copy)
        assert section in script
        caller = script.replace(section, "")
        assert "verify_release_tag" not in caller
        if copy == "install.sh":
            caller = caller[caller.index("run_server() {"):]
        call = caller.index("verify_and_rotate_release_tag")
        assert call < caller.index('"${SRC}/host/provision.sh"')

    @pytest.mark.parametrize("copy", ["cloud-init", "install.sh", "lima"])
    def test_each_copy_names_the_files_the_rotation_writes(self, copy):
        """The section writes host.env, the history and allowed_signers, and
        runs under `set -u`: the caller names all three, at the stack's paths,
        before the section is defined."""
        script = _first_boot_script(copy)
        before = script[:script.index("# --- release tags ---")]
        for name, file in (("ALLOWED_SIGNERS", "allowed_signers"), ("HOST_ENV", "host.env"),
                           ("RELEASE_KEY_HISTORY", "release-key-history")):
            assigned = re.findall(rf"^\s*{name}=(.*)$", before, re.MULTILINE)
            assert assigned in ([f"/srv/app/istota/{file}"], [f'"${{STACK}}/{file}"']), (name, assigned)
            if assigned[0].startswith('"${STACK}'):
                assert re.search(r"^\s*STACK=/srv/app/istota$", before, re.MULTILINE)

    def test_the_root_installer_verifies_the_tag_with_istota_stacks_own_code(self):
        """`install.sh --server` is the same bootstrap run by hand, so it
        carries the same copy, held the same way, and runs nothing from the
        checkout before the tag is verified."""
        stack = (HOST / "istota-stack").read_text()
        start = stack.index("# --- release tags ---")
        end = stack.index("# --- builds and images ---")
        section = stack[start:end].rstrip() + "\n"
        script = (REPO / "install.sh").read_text()
        run_server = script[script.index("run_server() {"):]

        assert section in script
        verify = run_server.index('object="$(verify_and_rotate_release_tag "$RELEASE_TAG")"')
        checkout = run_server.index('checkout --quiet --detach "${object}^{commit}"')
        assert verify < checkout < run_server.index("host/provision.sh")
        assert run_server.index("host/provision.sh") < run_server.index("istota-stack update")
        assert run_server.index("istota-stack update") < run_server.index("    server_setup\n")

    def test_the_terminal_setup_rebuilds_before_the_unit_starts(self):
        """The first build ran before config.toml existed: a config that needs
        Claude Code gets its rebuild after the wizard, before the unit starts.
        The browser setup does the same itself (`build_what_setup_needs`)."""
        terminal = _install_function("server_setup_in_terminal")
        setup = terminal.index("    istota-stack setup\n")
        check = terminal.index("istota-stack check-image || image_rc=$?")
        assert setup < check < terminal.index("systemctl enable --now istota-stack\n", check)
        assert terminal.index('istota-stack update "$RELEASE_TAG"', check) < terminal.index(
            "systemctl enable --now istota-stack\n", check)

    def test_the_root_installer_starts_the_setup_unit_cloud_init_starts(self):
        doc = yaml.safe_load((HOST / "cloud-init.yaml").read_text())
        bootstrap = next(f["content"] for f in doc["write_files"] if f["path"] == "/root/istota-bootstrap.sh")
        browser = _install_function("server_setup_in_browser")
        for script in (bootstrap, browser):
            start = script.index("systemctl start istota-setup.service\n")
            assert start < script.index("istota-stack setup-code 2>/dev/null", start)

    def test_install_server_starts_the_browser_setup_by_default(self, tmp_path):
        """ISSUE-717: `install.sh --server` ran the terminal wizard, so a server
        installed with it got a different first run from one cloud-init made."""
        result, calls = _run_server_setup(tmp_path, terminal=False, setup_code_fails=2)
        assert result.returncode == 0, result.stderr
        assert "systemctl start istota-setup.service" in calls
        assert calls.count("istota-stack setup-code") == 3
        assert "istota-stack setup\n" not in calls + "\n"
        assert "https://192.0.2.1/istota/setup#code=TEST" in result.stdout
        assert "SHA-256 fingerprint" in result.stdout

    def test_install_server_stops_waiting_once_the_unit_has_exited(self, tmp_path):
        """A setup that refused (a config copied out of an old state volume,
        port 443 taken) removes its files on exit, so setup-code can never
        answer; the installer says so at once rather than after five minutes."""
        result, calls = _run_server_setup(tmp_path, terminal=False, setup_code_fails=1000,
                                          unit_active=False)
        assert result.returncode == 1
        assert calls.count("istota-stack setup-code") == 1
        assert "journalctl -u istota-setup" in result.stderr

    def test_install_server_names_the_unit_when_no_code_comes(self, tmp_path):
        result, calls = _run_server_setup(tmp_path, terminal=False, setup_code_fails=1000)
        assert result.returncode == 1
        assert calls.count("istota-stack setup-code") == 60
        assert "journalctl -u istota-setup" in result.stderr

    def test_install_server_on_a_configured_stack_starts_no_setup(self, tmp_path):
        result, calls = _run_server_setup(tmp_path, terminal=False, configured=True)
        assert result.returncode == 0, result.stderr
        assert "systemctl" not in calls
        assert "already set up" in result.stdout

    def test_install_server_terminal_setup_keeps_the_wizard(self, tmp_path):
        """--terminal-setup keeps the old path. With no terminal it stops and
        prints the wizard's steps, as it did before; it never starts the unit."""
        result, calls = _run_server_setup(tmp_path, terminal=True)
        assert result.returncode == 0, result.stderr
        assert "systemctl" not in calls
        assert "istota-stack setup\n" in result.stdout

    def test_the_server_path_refuses_a_flag_it_does_not_know(self):
        """A mistyped --terminal-setup used to be dropped silently on the server
        path, which would now mean the other setup."""
        result = _run_installer_offline("--server", "--terminal-stup")
        assert result.returncode == 1, (result.stdout, result.stderr)
        assert "--terminal-stup" in result.stderr

    def test_terminal_setup_is_parsed_for_both_paths(self):
        """The server takes it as its own; the local install hands it to
        `istota-stack create`, whose default is the browser too (#732)."""
        # As root on Debian (the Linux tier's container) `--server` passes its
        # own checks and starts installing, which this test must never do.
        modes = ("--local",) if os.geteuid() == 0 else ("--server", "--local")
        for mode in modes:
            # Parsed: the run gets as far as its own checks (root, the machine,
            # Lima, the tag) rather than refusing the flag.
            result = _run_installer_offline(mode, "--terminal-setup")
            assert result.returncode != 0, mode
            assert "--terminal-setup" not in result.stderr, (mode, result.stderr)

    def test_standalone_is_refused_naming_what_replaced_it(self):
        """The standalone install is deleted; the flag stays only to say where
        to go instead, before anything is fetched or installed."""
        result = _run_installer_offline("--standalone")
        assert result.returncode == 1, (result.stdout, result.stderr)
        assert "--local" in result.stderr
        assert "import-standalone" in result.stderr
        script = (REPO / "install.sh").read_text()
        for gone in ("uv tool install", "install.json", "build-web-static"):
            assert gone not in script, gone

    @pytest.mark.parametrize("how", ["file", "pipe"])
    def test_help_prints_the_usage_from_a_file_and_through_the_curl_pipe(self, how):
        """#1202: the usage came from `sed ... "$0"` with GNU-only `\\?`, so
        macOS's sed printed nothing, and through `curl | bash -s --` `$0` was
        the shell rather than the script. The text is in the script itself.
        `file` can fail only with a BSD sed (the Mac); `pipe` fails anywhere."""
        with tempfile.TemporaryDirectory() as home:
            env = {"HOME": home, "PATH": "/usr/bin:/bin"}
            if how == "file":
                result = subprocess.run(
                    ["bash", str(INSTALL_SH), "--help"], capture_output=True, text=True,
                    timeout=30, stdin=subprocess.DEVNULL, env=env, start_new_session=True,
                )
            else:
                result = subprocess.run(
                    ["bash", "-s", "--", "--help"], input=INSTALL_SH.read_text(),
                    capture_output=True, text=True, timeout=30, env=env, start_new_session=True,
                )
        assert result.returncode == 0, result.stderr
        for flag in ("--server", "--local", "--tag TAG", "--signing-key KEY", "--terminal-setup"):
            assert flag in result.stdout, (flag, result.stdout)
        assert "\n# " not in result.stdout

    def test_the_root_installer_has_no_bare_metal_or_docker_arm(self):
        """The old --bare arm ran the deleted deploy/install.sh; --docker printed
        hand steps the stack replaced. Both are refused by name now."""
        for flag in ("--bare", "--docker"):
            result = _run_installer_offline(flag)
            assert result.returncode == 1, (flag, result.stdout, result.stderr)
            assert "--server" in result.stderr
        assert "deploy/install.sh" not in (REPO / "install.sh").read_text()


class TestTheLimaTemplate:
    """`host/lima/istota.yaml`, the local VM's template, in its two sources:
    a verified release tag, or a read-only checkout from the Mac."""

    @pytest.fixture
    def doc(self):
        return yaml.safe_load((HOST / "lima" / "istota.yaml").read_text())

    @staticmethod
    def _script(doc) -> str:
        (entry,) = doc["provision"]
        assert entry["mode"] == "system"
        return entry["script"]

    def test_only_the_checkout_and_the_workspace_cross_from_the_mac(self, doc):
        """Parity row L3's enforcement. The image alone as the base:
        `template:debian-13` adds a mount of the whole Mac home (row 7; the vm
        tier found it), and an added mount is the easiest way to break L3."""
        assert doc["base"] == ["template:_images/debian-13"]
        assert doc["mountType"] == "virtiofs"
        assert doc["mounts"] == [
            {"location": "{{.Param.ISTOTA_REPO}}", "mountPoint": "/mnt/istota-repo", "writable": False},
            {"location": "{{.Param.WORKSPACE}}", "mountPoint": "/srv/mount/host-folder", "writable": True},
            # Appliance mode: the release root, which only the VM's update reads.
            {"location": "{{.Param.RELEASE_DIR}}", "mountPoint": "/mnt/istota-release", "writable": False},
        ]

    def test_every_create_it_documents_drops_the_mounts_it_does_not_use(self):
        """A Lima mount cannot be empty, so each source drops the others':
        a create that kept the release mount with no RELEASE_DIR is refused."""
        text = (HOST / "lima" / "istota.yaml").read_text()
        header = text.split("minimumLimaVersion:", 1)[0]
        creates = header.split("limactl create")[1:]
        assert len(creates) == 3, "the release, appliance and checkout examples"
        drops = {mount: ["del(.mounts[]" in c and f'.mountPoint == "{mount}"' in c for c in creates]
                 for mount in ("/mnt/istota-repo", "/mnt/istota-release", "/srv/mount/host-folder")}
        release, appliance, checkout = range(3)
        assert drops["/mnt/istota-repo"][release] and drops["/mnt/istota-release"][release]
        assert drops["/mnt/istota-repo"][appliance] and not drops["/mnt/istota-release"][appliance]
        assert drops["/mnt/istota-release"][checkout]

    def test_the_vm_tier_drops_the_release_mount_too(self):
        lima = (REPO / "tests" / "vm" / "lima.py").read_text()
        assert "/mnt/istota-release" in lima

    def test_the_workspace_mount_is_where_the_host_folder_storage_reads_it(self, doc):
        workspace = doc["mounts"][1]["mountPoint"]
        for script in (HOST / "provision.sh", HOST / "istota-stack"):
            text = script.read_text()
            assert f"host-folder) echo {workspace} ;;" in text, script.name

    def test_the_vm_shape(self, doc):
        assert doc["vmType"] == "vz"
        assert doc["containerd"] == {"system": False, "user": False}
        assert doc["vmOpts"]["vz"]["rosetta"]["enabled"] is True
        # Not params: Lima reads them as numbers before it expands one, so a
        # caller sets them with `--cpus`, `--memory` and `--set`.
        assert doc["cpus"] == 4 and doc["memory"] == "4GiB"

    def test_the_vms_network(self, doc):
        """Lima ignores hostLoopback before 2.3, and takes the first forward
        that matches."""
        assert doc["minimumLimaVersion"] == "2.3.0"
        assert doc["networkOpts"] == {"hostLoopback": False}
        assert doc["portForwards"] == [
            # `--set '.portForwards[0]...'` moves this one, both sides.
            {"guestIP": "127.0.0.1", "guestPort": 8080, "hostIP": "127.0.0.1", "hostPort": 8080},
            {"guestIP": "127.0.0.1", "guestPort": 6080, "hostIP": "127.0.0.1", "hostPort": 6080},
            {"guestIP": "0.0.0.0", "guestIPMustBeZero": False, "proto": "any", "ignore": True},
        ]

    def test_every_param_is_read_by_the_provision_script(self, doc):
        """Lima refuses a declared param nothing reads, and a mount a caller
        drops at create stops reading its location param."""
        script = self._script(doc)
        assert set(doc["param"]) == {
            "ISTOTA_TAG", "RELEASE_SIGNING_KEY", "ISTOTA_REPO_URL", "ISTOTA_REPO", "WORKSPACE",
            "IMAGE", "RELEASE_DIR",
        }
        for name in doc["param"]:
            assert f"PARAM_{name}" in script, name
        assert doc["param"]["ISTOTA_REPO_URL"] == "https://github.com/istota-project/istota.git"
        assert all(doc["param"][name] == "" for name in (
            "ISTOTA_TAG", "RELEASE_SIGNING_KEY", "ISTOTA_REPO", "WORKSPACE", "IMAGE", "RELEASE_DIR"))

    @staticmethod
    def _appliance(script: str) -> str:
        start = script.index('if [ -n "$APPLIANCE" ]; then\n    bundle=')
        return script[start:script.index("elif ", start)]

    def test_an_appliance_installs_the_bundles_verified_tag(self, doc):
        """Appliance mode: no clone and no network. The tag comes from the
        bundle in the read-only release mount into the disk's own checkout,
        and is verified before anything from it runs, as a release's is."""
        script = self._script(doc)
        appliance = self._appliance(script)
        assert 'bundle="/mnt/istota-release/${TAG}/istota-${TAG}.bundle"' in appliance
        assert 'verified_git fetch --quiet "$bundle" "refs/tags/${TAG}:refs/tags/${TAG}"' in appliance
        assert "origin" not in appliance and "clone" not in appliance
        fetch = script.index('verified_git fetch --quiet "$bundle"')
        assert fetch < script.index('object="$(verify_and_rotate_release_tag "$TAG")"') < script.index('"${SRC}/host/provision.sh"')

    def test_an_appliance_asks_apt_for_nothing(self, doc):
        """The disk already has git; `apt-get update` offline spends minutes
        on DNS retries (Stage 1)."""
        script = self._script(doc)
        apt = script.index("apt-get update")
        guard = script.rindex('if [ -z "$APPLIANCE" ]; then', 0, apt)
        assert script[guard:apt].count("\n") == 1

    def test_an_appliance_and_a_checkout_are_not_both_taken(self, doc):
        script = self._script(doc)
        checkout = script[script.index('if [ -n "${PARAM_ISTOTA_REPO:-}" ]; then'):script.index("STACK=/srv/app/istota")]
        assert '${PARAM_IMAGE:-}${PARAM_RELEASE_DIR:-}' in checkout
        assert checkout.index("${PARAM_IMAGE:-}") < checkout.index("exec ")

    def test_an_appliance_needs_its_release_directory(self, doc):
        script = self._script(doc)
        release = script[script.index("STACK=/srv/app/istota"):]
        assert 'if [ -n "$APPLIANCE" ] && [ -z "${PARAM_RELEASE_DIR:-}" ]; then' in release

    def test_a_checkout_provisions_from_the_read_only_mount(self, doc):
        script = self._script(doc)
        checkout = script[script.index('if [ -n "${PARAM_ISTOTA_REPO:-}" ]; then'):script.index("STACK=/srv/app/istota")]
        assert "exec /mnt/istota-repo/host/provision.sh" in checkout
        # Both sources at once is refused rather than one picked.
        assert checkout.index('if [ -n "${PARAM_ISTOTA_TAG:-}" ]; then') < checkout.index("exec ")

    def test_a_release_verifies_the_tag_with_istota_stacks_own_code(self, doc):
        """The third copy of the tag verification, held like cloud-init's: the
        template runs before any verified code exists, so it cannot source it."""
        stack = (HOST / "istota-stack").read_text()
        start = stack.index("# --- release tags ---")
        end = stack.index("# --- builds and images ---")
        section = stack[start:end].rstrip() + "\n"
        script = self._script(doc)

        assert section in script
        verify = script.index('object="$(verify_and_rotate_release_tag "$TAG")"')
        checkout = script.index('verified_git checkout --quiet --detach "${object}^{commit}"')
        provision = script.index('"${SRC}/host/provision.sh"')
        assert script.index("git clone --quiet --no-checkout") < verify < checkout < provision
        # Nothing from the clone runs before the verification.
        assert script.replace(section, "").count("${SRC}/") == 2
        assert script.index("printf 'releases namespaces=\"git,istota-images\" %s\\n' \"$SIGNING_KEY\" > \"$ALLOWED_SIGNERS\"") < verify

    def test_a_release_is_bootstrapped_once(self, doc):
        """After the first provision `istota-stack update` owns the checkout;
        a later boot that checked ISTOTA_TAG out again would downgrade it."""
        script = self._script(doc)
        release = script[script.index("STACK=/srv/app/istota"):]
        guard = release.index('if [ -e "${STACK}/.lima-bootstrapped" ]; then\n    exit 0')
        assert guard < release.index("apt-get update")
        assert release.rstrip().endswith('touch "${STACK}/.lima-bootstrapped"')

    def test_the_script_parses(self, doc, tmp_path):
        path = tmp_path / "provision.sh"
        path.write_text(self._script(doc))
        result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen")
class TestTheTemplatesApplianceProvision:
    """The template's provision script run in appliance mode, against a fake
    stack directory and release mount: the disk's checkout, a git bundle of
    a signed tag, and a provision.sh that only records it ran."""

    TAG = "v1.0.0"

    @staticmethod
    def _keygen(path: Path) -> str:
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "releases", "-f", str(path)],
                       check=True, capture_output=True)
        return Path(f"{path}.pub").read_text().strip()

    @staticmethod
    def _git(cwd: Path, *args: str) -> None:
        env = {"PATH": os.environ["PATH"], "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "r", "GIT_AUTHOR_EMAIL": "r@example.invalid",
               "GIT_COMMITTER_NAME": "r", "GIT_COMMITTER_EMAIL": "r@example.invalid"}
        subprocess.run(["git", "-c", "init.defaultBranch=main", *args], cwd=cwd, env=env,
                       check=True, capture_output=True)

    def _world(self, tmp_path: Path, signing_key: Path,
               record: tuple[Path, Path] | None = None) -> dict:
        origin = tmp_path / "origin"
        (origin / "host").mkdir(parents=True)
        self._git(origin, "init", "-q")
        provision = origin / "host" / "provision.sh"
        provision.write_text('#!/bin/bash\necho "provision ran from $(git -C "$(dirname "$0")" describe --tags)" > "$PROVISION_MARK"\n')
        provision.chmod(0o755)
        if record is not None:
            rotation.write_record(origin / "host" / "release-keys", 1, *record)
        self._git(origin, "add", "-A")
        self._git(origin, "commit", "-q", "-m", "release")
        stack = tmp_path / "srv"
        stack.mkdir()
        # The disk's checkout, made before the tag: the bundle brings it.
        self._git(tmp_path, "clone", "-q", "--no-checkout", str(origin), str(stack / "src"))
        self._git(origin, "-c", "gpg.format=ssh", "-c", f"user.signingkey={signing_key}",
                  "tag", "-s", "-m", self.TAG, self.TAG)
        release = tmp_path / "release"
        (release / self.TAG).mkdir(parents=True)
        self._git(origin, "bundle", "create", "-q", str(release / self.TAG / f"istota-{self.TAG}.bundle"),
                  f"refs/tags/{self.TAG}")
        bindir = tmp_path / "bin"
        bindir.mkdir()
        write_stub(bindir / "apt-get", f'#!/bin/sh\necho "apt-get $*" >> {tmp_path}/apt-calls\nexit 1\n')
        return {"stack": stack, "release": release, "bin": bindir, "mark": tmp_path / "provisioned"}

    def _run(self, tmp_path: Path, world: dict, key: str) -> subprocess.CompletedProcess:
        doc = yaml.safe_load((HOST / "lima" / "istota.yaml").read_text())
        (entry,) = doc["provision"]
        script = (entry["script"].replace("/srv/app/istota", str(world["stack"]))
                  .replace("/mnt/istota-release", str(world["release"])))
        path = tmp_path / "lima-provision.sh"
        path.write_text(script)
        env = {
            "PATH": f"{world['bin']}:{os.environ['PATH']}", "HOME": str(tmp_path),
            "PROVISION_MARK": str(world["mark"]),
            "PARAM_ISTOTA_TAG": self.TAG, "PARAM_RELEASE_SIGNING_KEY": key,
            "PARAM_ISTOTA_REPO_URL": "https://github.com/istota-project/istota.git",
            "PARAM_ISTOTA_REPO": "", "PARAM_WORKSPACE": str(tmp_path / "ws"),
            "PARAM_IMAGE": "/Users/someone/Library/istota-appliance.raw",
            "PARAM_RELEASE_DIR": "/Users/someone/Library/release",
        }
        return subprocess.run(["bash", str(path)], env=env, capture_output=True, text=True, timeout=60)

    def test_the_bundles_signed_tag_is_provisioned_offline(self, tmp_path):
        key = tmp_path / "release_key"
        public = self._keygen(key)
        world = self._world(tmp_path, key)
        result = self._run(tmp_path, world, public)
        assert result.returncode == 0, result.stdout + result.stderr
        assert world["mark"].read_text() == f"provision ran from {self.TAG}\n"
        assert not (tmp_path / "apt-calls").exists()
        assert (world["stack"] / ".lima-bootstrapped").exists()
        assert f"RELEASE_SIGNING_KEY={public}\n" in (world["stack"] / "host.env").read_text()

    def test_a_tag_signed_by_another_key_is_refused(self, tmp_path):
        key, other = tmp_path / "release_key", tmp_path / "other_key"
        public = self._keygen(key)
        self._keygen(other)
        world = self._world(tmp_path, other)
        result = self._run(tmp_path, world, public)
        assert result.returncode == 65, result.stdout + result.stderr
        assert "not signed by the key" in result.stderr
        assert not world["mark"].exists()
        assert not (world["stack"] / ".lima-bootstrapped").exists()

    def test_a_missing_bundle_is_refused(self, tmp_path):
        key = tmp_path / "release_key"
        public = self._keygen(key)
        world = self._world(tmp_path, key)
        (world["release"] / self.TAG / f"istota-{self.TAG}.bundle").unlink()
        result = self._run(tmp_path, world, public)
        assert result.returncode != 0
        assert not world["mark"].exists()

    def _rotated(self, tmp_path: Path) -> tuple[dict, Path, Path]:
        """A VM made with key A, from a release signed by B that carries the
        record A to B."""
        old = rotation.keygen(tmp_path / "old_key")
        new = rotation.keygen(tmp_path / "new_key")
        return self._world(tmp_path, new, record=(old, new)), old, new

    def test_a_release_signed_by_the_rotated_key_is_provisioned(self, tmp_path):
        world, old, new = self._rotated(tmp_path)
        result = self._run(tmp_path, world, rotation.pub(old))
        assert result.returncode == 0, result.stdout + result.stderr
        assert world["mark"].read_text() == f"provision ran from {self.TAG}\n"
        assert f"RELEASE_SIGNING_KEY={rotation.pub(new)}\n" in (world["stack"] / "host.env").read_text()
        assert (world["stack"] / "allowed_signers").read_text() == (
            f'releases namespaces="git,istota-images" {rotation.pub(new)}\n')
        (line,) = (world["stack"] / "release-key-history").read_text().splitlines()
        assert line.startswith(f"1 {rotation.fp(old)} {rotation.fp(new)} ") and line.endswith(" rotation")

    def test_a_release_older_than_the_branchs_last_rotation_is_provisioned(self, tmp_path):
        """The clone's HEAD is the branch's tip, which has since rotated away
        from the release's key too. Nothing is deployed from it, so it retires
        nothing on this VM."""
        world, old, new = self._rotated(tmp_path)
        origin, src = tmp_path / "origin", world["stack"] / "src"
        rotation.write_record(origin / "host" / "release-keys", 2, new, rotation.keygen(tmp_path / "next_key"))
        self._git(origin, "add", "-A")
        self._git(origin, "commit", "-q", "-m", "rotate again")
        self._git(src, "fetch", "-q", "origin", "main")
        self._git(src, "update-ref", "HEAD", "FETCH_HEAD")
        result = self._run(tmp_path, world, rotation.pub(old))
        assert result.returncode == 0, result.stdout + result.stderr
        assert world["mark"].read_text() == f"provision ran from {self.TAG}\n"
        assert f"RELEASE_SIGNING_KEY={rotation.pub(new)}\n" in (world["stack"] / "host.env").read_text()

    def test_a_rerun_after_the_rotation_keeps_the_new_key(self, tmp_path):
        """The provision script runs at every boot until it has finished once.
        A run that adopted the new key and then failed is run again with the
        same RELEASE_SIGNING_KEY param, the key the history retired: that is
        not a different key to refuse, and the VM stays on the new one."""
        world, old, new = self._rotated(tmp_path)
        assert self._run(tmp_path, world, rotation.pub(old)).returncode == 0
        (world["stack"] / ".lima-bootstrapped").unlink()
        world["mark"].unlink()
        history = (world["stack"] / "release-key-history").read_text()

        result = self._run(tmp_path, world, rotation.pub(old))
        assert result.returncode == 0, result.stdout + result.stderr
        assert world["mark"].read_text() == f"provision ran from {self.TAG}\n"
        assert f"RELEASE_SIGNING_KEY={rotation.pub(new)}\n" in (world["stack"] / "host.env").read_text()
        assert (world["stack"] / "allowed_signers").read_text() == (
            f'releases namespaces="git,istota-images" {rotation.pub(new)}\n')
        assert (world["stack"] / "release-key-history").read_text() == history

    def test_a_rerun_after_a_stop_before_the_history_keeps_the_new_key(self, tmp_path):
        """Adoption wrote host.env and stopped before the history line: the
        param key A is in no history, but the record in the checkout retires
        it, so the boot keeps host.env's B rather than exiting 78 on every
        boot after."""
        world, old, new = self._rotated(tmp_path)
        (world["stack"] / "host.env").write_text(f"RELEASE_SIGNING_KEY={rotation.pub(new)}\n")
        (world["stack"] / "allowed_signers").write_text(
            f'releases namespaces="git,istota-images" {rotation.pub(old)}\n')

        result = self._run(tmp_path, world, rotation.pub(old))
        assert result.returncode == 0, result.stdout + result.stderr
        assert world["mark"].read_text() == f"provision ran from {self.TAG}\n"
        assert (world["stack"] / "host.env").read_text() == f"RELEASE_SIGNING_KEY={rotation.pub(new)}\n"
        assert (world["stack"] / "allowed_signers").read_text() == (
            f'releases namespaces="git,istota-images" {rotation.pub(new)}\n')

    def test_a_key_the_history_never_retired_is_still_refused(self, tmp_path):
        world, old, new = self._rotated(tmp_path)
        assert self._run(tmp_path, world, rotation.pub(old)).returncode == 0
        (world["stack"] / ".lima-bootstrapped").unlink()
        other = rotation.keygen(tmp_path / "other_key")
        result = self._run(tmp_path, world, rotation.pub(other))
        assert result.returncode == 78, result.stdout + result.stderr
        assert "already names a different RELEASE_SIGNING_KEY" in result.stderr


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen")
class TestTheFirstBootFollowsARotation:
    """cloud-init's bootstrap and `install.sh --server`'s copy of the release
    tags section, run against a real repository whose newest release is signed
    by key B and carries the record A to B, on a machine trusting A."""

    OLD_TAG, NEW_TAG = "v1.0.0", "v1.1.0"

    @staticmethod
    def _git(cwd: Path, *args: str) -> None:
        TestTheTemplatesApplianceProvision._git(cwd, *args)

    def _origin(self, tmp_path: Path, old: Path, new: Path, *, new_tag_key: Path | None = None) -> Path:
        """v1.0.0 signed by A, then v1.1.0 carrying the record and signed by B
        (or by `new_tag_key`). provision.sh records the host.env it was run with."""
        origin = tmp_path / "origin"
        (origin / "host").mkdir(parents=True)
        self._git(origin, "init", "-q")
        provision = origin / "host" / "provision.sh"
        provision.write_text('#!/bin/bash\n{ git -C "$(dirname "$0")" describe --tags; cat "$STACK_HOST_ENV"; } > "$PROVISION_MARK"\n')
        provision.chmod(0o755)
        self._git(origin, "add", "-A")
        self._git(origin, "commit", "-q", "-m", "first")
        self._git(origin, "-c", "gpg.format=ssh", "-c", f"user.signingkey={old}",
                  "tag", "-s", "-m", self.OLD_TAG, self.OLD_TAG)
        rotation.write_record(origin / "host" / "release-keys", 1, old, new)
        self._git(origin, "add", "-A")
        self._git(origin, "commit", "-q", "-m", "rotate")
        self._git(origin, "-c", "gpg.format=ssh", "-c", f"user.signingkey={new_tag_key or new}",
                  "tag", "-s", "-m", self.NEW_TAG, self.NEW_TAG)
        return origin

    def _env(self, tmp_path: Path, stack: Path, bindir: Path) -> dict:
        return {"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(tmp_path),
                "GIT_CONFIG_NOSYSTEM": "1", "PROVISION_MARK": str(tmp_path / "provisioned"),
                "STACK_HOST_ENV": str(stack / "host.env")}

    def _bootstrap(self, tmp_path: Path, origin: Path, old: Path) -> tuple[subprocess.CompletedProcess, Path]:
        """The bootstrap as cloud-init writes and runs it: host.env from
        write_files with key A filled in, then the script, with apt-get,
        systemctl, sleep and the installed istota-stack as recording stubs."""
        stack = tmp_path / "srv"
        stack.mkdir()
        doc = yaml.safe_load((HOST / "cloud-init.yaml").read_text())
        host_env = next(f["content"] for f in doc["write_files"] if f["path"] == "/srv/app/istota/host.env")
        (stack / "host.env").write_text(
            re.sub(r"^RELEASE_SIGNING_KEY=.*$", f"RELEASE_SIGNING_KEY={rotation.pub(old)}", host_env, flags=re.MULTILINE))
        bindir = tmp_path / "bin"
        bindir.mkdir()
        calls = tmp_path / "calls"
        for name in ("apt-get", "systemctl", "sleep", "istota-stack"):
            _stub(bindir, name, f'echo "{name} $*" >> "{calls}"\nexit 0\n')
        script = (_bootstrap_script()
                  .replace('REPO_URL="https://github.com/istota-project/istota.git"', f'REPO_URL="{origin}"')
                  .replace("/usr/local/sbin/istota-stack", str(bindir / "istota-stack"))
                  .replace("/srv/app/istota", str(stack)))
        path = tmp_path / "istota-bootstrap.sh"
        path.write_text(script)
        result = subprocess.run(["bash", str(path)], env=self._env(tmp_path, stack, bindir),
                                capture_output=True, text=True, timeout=60)
        return result, stack

    def test_cloud_init_installs_the_newest_release_on_the_rotated_key(self, tmp_path):
        old = rotation.keygen(tmp_path / "old_key")
        new = rotation.keygen(tmp_path / "new_key")
        origin = self._origin(tmp_path, old, new)
        result, stack = self._bootstrap(tmp_path, origin, old)

        assert result.returncode == 0, result.stdout + result.stderr
        assert f"release key rotated: {rotation.fp(old)} -> {rotation.fp(new)} (record 1)" in result.stderr
        # provision.sh ran from the new release and read the adopted key.
        provisioned = (tmp_path / "provisioned").read_text().splitlines()
        assert provisioned[0] == self.NEW_TAG
        assert f"RELEASE_SIGNING_KEY={rotation.pub(new)}" in provisioned
        assert f"RELEASE_SIGNING_KEY={rotation.pub(old)}" not in provisioned
        assert (stack / "allowed_signers").read_text() == f'releases namespaces="git,istota-images" {rotation.pub(new)}\n'
        (line,) = (stack / "release-key-history").read_text().splitlines()
        assert re.fullmatch(rf"1 {re.escape(rotation.fp(old))} {re.escape(rotation.fp(new))} \S+Z rotation", line)
        assert f"istota-stack update {self.NEW_TAG}\n" in (tmp_path / "calls").read_text()

    def test_cloud_init_refuses_a_release_signed_by_a_third_key(self, tmp_path):
        old = rotation.keygen(tmp_path / "old_key")
        new = rotation.keygen(tmp_path / "new_key")
        third = rotation.keygen(tmp_path / "third_key")
        origin = self._origin(tmp_path, old, new, new_tag_key=third)
        result, stack = self._bootstrap(tmp_path, origin, old)

        assert result.returncode == 65, result.stdout + result.stderr
        assert f"not signed by the key in {stack}/allowed_signers" in result.stderr
        assert not (tmp_path / "provisioned").exists()
        assert f"RELEASE_SIGNING_KEY={rotation.pub(old)}\n" in (stack / "host.env").read_text()
        assert (stack / "allowed_signers").read_text() == f'releases namespaces="git,istota-images" {rotation.pub(old)}\n'
        assert not (stack / "release-key-history").exists()
        assert "istota-stack update" not in (tmp_path / "calls").read_text()

    def test_the_root_installers_copy_runs_with_its_own_variables(self, tmp_path):
        """install.sh's variables, helpers and section under `set -euo
        pipefail`, as run_server reaches the verification. The rest of
        run_server needs root on Debian; this is the part the walk reads."""
        old = rotation.keygen(tmp_path / "old_key")
        new = rotation.keygen(tmp_path / "new_key")
        origin = self._origin(tmp_path, old, new)
        stack = tmp_path / "srv"
        script = INSTALL_SH.read_text()
        variables = script[script.index("STACK=/srv/app/istota\n"):script.index("\n_BOLD=")]
        section = script[script.index("# --- release tags ---"):script.index("\n# --- ", script.index("# --- release tags ---") + 1)]
        program = "\n".join([
            "set -euo pipefail",
            variables.replace("/srv/app/istota", str(stack)),
            _install_helpers(script),
            section,
            'mkdir -p "$STACK"',
            f'printf "RELEASE_SIGNING_KEY=%s\\n" "{rotation.pub(old)}" > "$HOST_ENV"',
            f"printf 'releases namespaces=\"git,istota-images\" %s\\n' \"{rotation.pub(old)}\" > \"$ALLOWED_SIGNERS\"",
            f'git clone --quiet --no-checkout "{origin}" "$SRC"',
            f'verify_and_rotate_release_tag "{self.NEW_TAG}"',
        ])
        result = subprocess.run([BASH, "-c", program], env=self._env(tmp_path, stack, tmp_path),
                                capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (stack / "host.env").read_text() == f"RELEASE_SIGNING_KEY={rotation.pub(new)}\n"
        assert (stack / "allowed_signers").read_text() == f'releases namespaces="git,istota-images" {rotation.pub(new)}\n'
        assert len((stack / "release-key-history").read_text().splitlines()) == 1

    def _rerun(self, tmp_path: Path, *, host_env: Path, allowed: Path, given: str = "") -> tuple[subprocess.CompletedProcess, Path, Path]:
        """`install.sh --server` run again on a host that already followed
        the rotation A to B: the history says so, host.env names `host_env`
        and allowed_signers `allowed`. run_server's key step, then the
        verification, as run_server reaches it; the rest needs root on Debian."""
        old, new = tmp_path / "old_key", tmp_path / "new_key"
        origin = self._origin(tmp_path, old, new)
        stack = tmp_path / "srv"
        stack.mkdir()
        (stack / "host.env").write_text(f"INGRESS=local\nRELEASE_SIGNING_KEY={rotation.pub(host_env)}\n")
        (stack / "allowed_signers").write_text(f'releases namespaces="git,istota-images" {rotation.pub(allowed)}\n')
        (stack / "release-key-history").write_text(
            f"1 {rotation.fp(old)} {rotation.fp(new)} 2027-01-15T10:22:03Z rotation\n")
        script = INSTALL_SH.read_text()
        variables = script[script.index("STACK=/srv/app/istota\n"):script.index("\n_BOLD=")]
        section = script[script.index("# --- release tags ---"):script.index("\n# --- ", script.index("# --- release tags ---") + 1)]
        key_step = script[script.index("# --- end server setup ---"):script.index("\nrun_server() {")]
        program = "\n".join([
            "set -euo pipefail",
            variables.replace("/srv/app/istota", str(stack)),
            re.search(r"^DEFAULT_SIGNING_KEY=.*$", script, re.MULTILINE).group(0),
            re.search(r"^SUPERSEDED_SIGNING_KEYS=.*$", script, re.MULTILINE).group(0),
            _install_helpers(script),
            section,
            key_step,
            f'SIGNING_KEY="{given}"',
            "trust_server_release_key",
            f'git clone --quiet --no-checkout "{origin}" "$SRC"',
            f'verify_and_rotate_release_tag "{self.NEW_TAG}"',
        ])
        result = subprocess.run([BASH, "-c", program], env=self._env(tmp_path, stack, tmp_path),
                                capture_output=True, text=True, timeout=60)
        return result, stack, origin

    @staticmethod
    def _keys(tmp_path: Path) -> tuple[Path, Path]:
        return rotation.keygen(tmp_path / "old_key"), rotation.keygen(tmp_path / "new_key")

    def test_a_rerun_over_a_retired_key_in_host_env_keeps_the_current_one(self, tmp_path):
        """A restored or stale host.env naming A, with allowed_signers on B:
        the re-run keeps B, puts it back into host.env, and the B-signed tag
        verifies. Before, allowed_signers was rewritten to A and the tag
        refused with 65."""
        old, new = self._keys(tmp_path)
        result, stack, _ = self._rerun(tmp_path, host_env=old, allowed=new)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (stack / "allowed_signers").read_text() == f'releases namespaces="git,istota-images" {rotation.pub(new)}\n'
        assert (stack / "host.env").read_text() == f"INGRESS=local\nRELEASE_SIGNING_KEY={rotation.pub(new)}\n"
        assert f"retired key ({rotation.fp(old)})" in result.stdout + result.stderr
        assert len((stack / "release-key-history").read_text().splitlines()) == 1

    def test_a_rerun_given_the_retired_key_keeps_the_current_one(self, tmp_path):
        """`--signing-key A` on a host that rotated from A to B is no change,
        as the role and the Mac CLI treat it, rather than a different key."""
        old, new = self._keys(tmp_path)
        result, stack, _ = self._rerun(tmp_path, host_env=new, allowed=new, given=rotation.pub(old))
        assert result.returncode == 0, result.stdout + result.stderr
        assert (stack / "allowed_signers").read_text() == f'releases namespaces="git,istota-images" {rotation.pub(new)}\n'
        assert (stack / "host.env").read_text() == f"INGRESS=local\nRELEASE_SIGNING_KEY={rotation.pub(new)}\n"
        assert "rotated away from" in result.stderr

    def test_a_rerun_given_a_key_never_trusted_here_is_still_refused(self, tmp_path):
        old, new = self._keys(tmp_path)
        stranger = rotation.keygen(tmp_path / "stranger")
        result, stack, _ = self._rerun(tmp_path, host_env=new, allowed=new, given=rotation.pub(stranger))
        assert result.returncode == 1, result.stdout + result.stderr
        assert "already names a different RELEASE_SIGNING_KEY" in result.stderr
        assert (stack / "allowed_signers").read_text() == f'releases namespaces="git,istota-images" {rotation.pub(new)}\n'

    def test_a_rerun_with_no_current_key_anywhere_writes_nothing(self, tmp_path):
        """host.env and allowed_signers both on the retired A: nothing is
        written, and the message names trust-signer, as provision.sh's does."""
        old, _ = self._keys(tmp_path)
        result, stack, _ = self._rerun(tmp_path, host_env=old, allowed=old)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "trust-signer" in result.stderr
        assert (stack / "allowed_signers").read_text() == f'releases namespaces="git,istota-images" {rotation.pub(old)}\n'
        assert (stack / "host.env").read_text() == f"INGRESS=local\nRELEASE_SIGNING_KEY={rotation.pub(old)}\n"


RELEASE_KEY_FILE = HOST / "release-signing-key.pub"
RELEASE_KEY_FINGERPRINT = "SHA256:BPosfrLKE7yrPzeoXFauxldJI2RaPWHYM174UzOBPng"
# The key v0.44.0 to v0.55.0 were signed with: host/release-keys/ starts here.
FIRST_RELEASE_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIM8wnX7YSjgMETMV8EOf/hQ6J5HpZsw9WfY/r0Glfq4z istota-releases"
)
MAC_STACK = HOST / "mac" / "istota-stack"
# The Mac's own bash is 3.2, and newest_release_tag runs there too.
BASH = "/bin/bash" if Path("/bin/bash").exists() else "bash"


def _release_key() -> str:
    return RELEASE_KEY_FILE.read_text().rstrip("\n")


def _bootstrap_script() -> str:
    doc = yaml.safe_load((HOST / "cloud-init.yaml").read_text())
    return next(f["content"] for f in doc["write_files"] if f["path"] == "/root/istota-bootstrap.sh")


def _newest_section(text: str) -> str:
    start = text.index("# --- newest release ---")
    end = text.index("# --- end newest release ---")
    return text[start:end] + "# --- end newest release ---\n"


def _default_key_in(path: Path) -> str:
    (value,) = re.findall(r"^DEFAULT_SIGNING_KEY='([^'\n]*)'$", path.read_text(), re.MULTILINE)
    return value


class TestTheProjectReleaseKey:
    """The public half of the key every release tag is signed with, so an
    install needs no key pasted. `host/release-signing-key.pub` is the one
    authoritative copy; every other is held to it byte for byte."""

    def test_the_file_is_one_ssh_public_key_line(self):
        text = RELEASE_KEY_FILE.read_text()
        assert text.endswith("\n") and text.count("\n") == 1
        kind, blob, comment = _release_key().split(" ")
        # ed25519 signed v0.44.0 to v0.55.0; RSA-4096 is the interim key after.
        assert kind in ("ssh-ed25519", "ssh-rsa")
        # Not the key file's own comment, an address the private-data scan reads.
        assert comment == "istota-releases"

    @pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen")
    def test_its_fingerprint_is_the_published_one(self):
        result = subprocess.run(["ssh-keygen", "-lf", str(RELEASE_KEY_FILE)],
                                capture_output=True, text=True, check=True)
        assert result.stdout.split()[1] == RELEASE_KEY_FINGERPRINT

    @pytest.mark.parametrize("page", [
        "reference/release-signing.md",
        "how-to/install/install-on-a-server.md",
        "how-to/install/install-on-a-mac-from-the-command-line.md",
    ])
    def test_each_page_publishes_that_fingerprint(self, page):
        assert f"`{RELEASE_KEY_FINGERPRINT}`" in (REPO / "docs" / page).read_text()

    def test_the_former_keys_are_the_ones_the_records_rotated_away_from(self):
        page = (REPO / "docs/reference/release-signing.md").read_text()
        section = page.split("## Former keys\n", 1)[1].split("\n## ", 1)[0]
        records = sorted((HOST / "release-keys").glob("*.rotation"))
        rotated = {
            line.split()[1] for record in records
            for line in record.read_text().splitlines() if line.startswith("from ")
        }
        assert rotated
        assert set(re.findall(r"`(SHA256:[^`]+)`", section)) == rotated

    @pytest.mark.parametrize("script", [REPO / "install.sh", MAC_STACK])
    def test_the_installers_default_to_it(self, script):
        assert _default_key_in(script) == _release_key()

    def test_cloud_init_writes_it_into_host_env(self):
        doc = yaml.safe_load((HOST / "cloud-init.yaml").read_text())
        host_env = next(f["content"] for f in doc["write_files"] if f["path"] == "/srv/app/istota/host.env")
        assert f"RELEASE_SIGNING_KEY={_release_key()}\n" in host_env
        assert "replace-me" not in host_env

    def test_the_management_role_defaults_to_it(self):
        defaults = yaml.safe_load((REPO / "ansible" / "defaults" / "main.yml").read_text())
        assert defaults["istota_release_signing_key"] == _release_key()

    @pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen")
    def test_the_rotation_records_lead_from_the_first_key_to_this_one(self):
        """Every record in host/release-keys/ follows from the key before it,
        signed by both keys, and the last one names this key. With no records,
        this key is still the first one."""
        _, head = rotation.chain(HOST / "release-keys", FIRST_RELEASE_KEY)
        assert head == _release_key()

    @pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen")
    @pytest.mark.parametrize("script", [REPO / "install.sh", MAC_STACK])
    def test_the_superseded_list_is_the_records_from_keys(self, script):
        froms, _ = rotation.chain(HOST / "release-keys", FIRST_RELEASE_KEY)
        (value,) = re.findall(r"^SUPERSEDED_SIGNING_KEYS='([^'\n]*)'$", script.read_text(), re.MULTILINE)
        assert value == " ".join(froms)

    def test_the_records_directory_says_what_it_holds(self):
        readme = (HOST / "release-keys" / "README.md").read_text()
        assert "docs/reference/release-signing.md" in readme
        assert "scripts/rotate-release-key.sh" in readme

    @pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen")
    def test_the_documented_fingerprint_command_reads_allowed_signers(self, tmp_path):
        """`ssh-keygen -lf` refuses an allowed_signers line; the docs give a
        command that takes the key out of it first."""
        signers = tmp_path / "allowed_signers"
        signers.write_text(f'releases namespaces="git" {_release_key()}\n')
        result = subprocess.run(
            ["sh", "-c", f"awk '{{print $3, $4}}' {signers} | ssh-keygen -lf -"],
            capture_output=True, text=True, check=True,
        )
        assert RELEASE_KEY_FINGERPRINT in result.stdout


class TestEveryAllowedSignersWriterTrustsTheKeyForImages:
    """`update --images` verifies the images manifest with `ssh-keygen -Y
    verify -n istota-images` against the same allowed_signers line tags are
    verified with, so every writer of that line names both namespaces, in the
    same bytes. provision.sh writes through `changed_file`, so a host's
    `namespaces="git"` line is replaced on its next provision. An update that
    follows a key rotation writes it too (`adopt_release_key`), and so does
    the tag check's temporary file for the key the walk reached."""

    WRITERS = [
        ("host/provision.sh", 'changed_file "${STACK}/allowed_signers" "releases namespaces=\\"git,istota-images\\" ${signing_key}"'),
        ("host/istota-stack", "printf 'releases namespaces=\"git,istota-images\" %s\\n' \"$1\" > \"$ALLOWED_SIGNERS\""),
        ("host/istota-stack", "printf 'releases namespaces=\"git,istota-images\" %s\\n' \"$head\" > \"$tmp\""),
        ("host/istota-stack", "printf 'releases namespaces=\"git,istota-images\" %s\\n' \"$head\" > \"${scratch}/allowed_signers\""),
        ("host/lima/istota.yaml", "printf 'releases namespaces=\"git,istota-images\" %s\\n' \"$SIGNING_KEY\" > \"$ALLOWED_SIGNERS\""),
        ("host/cloud-init.yaml", "printf 'releases namespaces=\"git,istota-images\" %s\\n' \"$key\" > \"$ALLOWED_SIGNERS\""),
        ("install.sh", "printf 'releases namespaces=\"git,istota-images\" %s\\n' \"$SIGNING_KEY\" > \"$ALLOWED_SIGNERS\""),
    ]

    @pytest.mark.parametrize(("path", "writer"), WRITERS)
    def test_the_writer_names_both_namespaces(self, path, writer):
        text = (REPO / path).read_text()
        assert writer in text
        assert 'namespaces=\\"git\\"' not in text and "namespaces=\"git\" " not in text

    def test_every_writer_in_istota_stack_is_listed(self):
        """A new allowed_signers writer in istota-stack joins the list above."""
        text = (REPO / "host" / "istota-stack").read_text()
        listed = [writer for path, writer in self.WRITERS if path == "host/istota-stack"]
        assert text.count("printf 'releases namespaces=") == len(listed)


class TestNewestReleaseTag:
    """`newest_release_tag`: the tag a run with no tag named installs. It
    only picks; the tag it prints is then verified like any other."""

    @staticmethod
    def newest(names: str) -> subprocess.CompletedProcess:
        section = _newest_section((HOST / "istota-stack").read_text())
        return subprocess.run(
            [BASH, "-c", "set -euo pipefail\n" + section + "newest_release_tag\n"],
            input=names, capture_output=True, text=True, timeout=30,
        )

    @pytest.mark.parametrize("script", [REPO / "install.sh", MAC_STACK])
    def test_the_copies_are_istota_stacks_byte_for_byte(self, script):
        assert _newest_section(script.read_text()) == _newest_section((HOST / "istota-stack").read_text())

    def test_cloud_inits_copy_is_istota_stacks_byte_for_byte(self):
        assert _newest_section(_bootstrap_script()) == _newest_section((HOST / "istota-stack").read_text())

    @pytest.mark.parametrize(("names", "newest"), [
        ("v0.9.9\nv0.10.0\nv0.2.0\n", "v0.10.0"),
        ("v1.9.10\nv1.10.0\n", "v1.10.0"),
        ("v9.99.99\nv10.0.0\nv2.0.0\n", "v10.0.0"),
        ("v0.44.0\n", "v0.44.0"),
        ("v1.0.0\nv1.2.0-rc1\nmain-0123456789ab\n1.2.3\nv1.2\nv2\nv3.0.0.1\nxv9.0.0\n", "v1.0.0"),
    ])
    def test_it_picks_the_highest_version(self, names, newest):
        result = self.newest(names)
        assert result.returncode == 0, result.stderr
        assert result.stdout == f"{newest}\n"

    @pytest.mark.parametrize("names", ["", "\n", "v1.2.0-rc1\nmain-abc\n1.2.3\nv1.2\n"])
    def test_with_no_release_name_it_prints_nothing_and_fails(self, names):
        result = self.newest(names)
        assert result.returncode != 0
        assert result.stdout == ""


class TestInstallingTheNewestRelease:
    """`install.sh --server` and `--local` with no --tag and no --signing-key:
    the project's key, and the newest release, verified as a named one is."""

    @staticmethod
    def program(*parts: str) -> str:
        script = INSTALL_SH.read_text()
        helpers = _install_helpers(script)
        default = re.search(r"^DEFAULT_SIGNING_KEY=.*$", script, re.MULTILINE).group(0)
        return "\n".join(["set -euo pipefail", helpers, default, *parts])

    def signing_key(self, tmp_path, given: str = "", recorded: str | None = None,
                    superseded: str | None = None):
        host_env = tmp_path / "host.env"
        if recorded is not None:
            host_env.write_text(f"INGRESS=local\nRELEASE_SIGNING_KEY={recorded}\n")
        script = INSTALL_SH.read_text()
        listed = re.search(r"^SUPERSEDED_SIGNING_KEYS=.*$", script, re.MULTILINE).group(0)
        section = script[script.index("# --- release tags ---"):script.index("\n# --- ", script.index("# --- release tags ---") + 1)]
        program = self.program(
            f'HOST_ENV="{host_env}"; SIGNING_KEY="{given}"',
            f'RELEASE_KEY_HISTORY="{tmp_path / "release-key-history"}"',
            listed if superseded is None else f"SUPERSEDED_SIGNING_KEYS='{superseded}'",
            section,
            _install_function("host_env_key"),
            _install_function("superseded_signing_key"),
            _install_function("retired_on_this_host"),
            _install_function("server_signing_key"),
            "server_signing_key",
        )
        return subprocess.run([BASH, "-c", program], capture_output=True, text=True, timeout=30)

    def test_the_superseded_list_holds_fingerprints(self):
        (value,) = re.findall(r"^SUPERSEDED_SIGNING_KEYS='([^'\n]*)'$", INSTALL_SH.read_text(), re.MULTILINE)
        assert all(re.fullmatch(r"SHA256:[A-Za-z0-9+/]+", fp) for fp in value.split())

    @pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen")
    def test_the_projects_key_over_a_superseded_recorded_key_keeps_the_recorded_one(self, tmp_path):
        """A host installed before a rotation records the old key; the newer
        installer's own default is then not a different key. The recorded
        key stays, and the first verification walks the records to the new one."""
        old = rotation.keygen(tmp_path / "old_key")
        result = self.signing_key(tmp_path, given=_release_key(), recorded=rotation.pub(old),
                                  superseded=f"SHA256:AAAAunrelated {rotation.fp(old)}")
        assert result.returncode == 0, result.stderr
        assert result.stdout == f"{rotation.pub(old)}\n"
        assert "rotated away from" in result.stderr

    @pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen")
    def test_another_key_over_a_superseded_recorded_key_is_still_refused(self, tmp_path):
        old = rotation.keygen(tmp_path / "old_key")
        fork = rotation.keygen(tmp_path / "fork_key")
        result = self.signing_key(tmp_path, given=rotation.pub(fork), recorded=rotation.pub(old),
                                  superseded=rotation.fp(old))
        assert result.returncode == 1
        assert result.stdout == ""
        assert "already names a different RELEASE_SIGNING_KEY" in result.stderr

    @pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen")
    def test_the_projects_key_over_a_recorded_key_not_superseded_is_still_refused(self, tmp_path):
        fork = rotation.keygen(tmp_path / "fork_key")
        result = self.signing_key(tmp_path, given=_release_key(), recorded=rotation.pub(fork),
                                  superseded="SHA256:AAAAunrelated")
        assert result.returncode == 1
        assert "already names a different RELEASE_SIGNING_KEY" in result.stderr

    def test_with_no_key_anywhere_it_is_the_projects(self, tmp_path):
        result = self.signing_key(tmp_path)
        assert result.returncode == 0, result.stderr
        assert result.stdout == f"{_release_key()}\n"

    def test_a_given_key_wins_over_the_default(self, tmp_path):
        result = self.signing_key(tmp_path, given="ssh-ed25519 AAAAfork fork")
        assert result.stdout == "ssh-ed25519 AAAAfork fork\n"

    def test_a_recorded_key_wins_over_the_default(self, tmp_path):
        """A host that installed a fork's releases keeps verifying against the
        fork's key; the default never replaces what host.env records."""
        result = self.signing_key(tmp_path, recorded="ssh-ed25519 AAAAfork fork")
        assert result.returncode == 0, result.stderr
        assert result.stdout == "ssh-ed25519 AAAAfork fork\n"

    def test_the_recorded_key_given_again_is_accepted(self, tmp_path):
        result = self.signing_key(tmp_path, given="ssh-ed25519 AAAAfork fork", recorded="ssh-ed25519 AAAAfork fork")
        assert result.returncode == 0, result.stderr
        assert result.stdout == "ssh-ed25519 AAAAfork fork\n"

    def test_a_different_key_than_the_recorded_one_is_refused(self, tmp_path):
        result = self.signing_key(tmp_path, given=_release_key(), recorded="ssh-ed25519 AAAAfork fork")
        assert result.returncode == 1
        assert result.stdout == ""
        assert "already names a different RELEASE_SIGNING_KEY" in result.stderr

    def test_the_server_resolves_the_tag_after_the_clone_and_verifies_it(self):
        run_server = _install_function("run_server")
        clone = run_server.index('git clone --quiet --no-checkout "$REPO_URL" "$SRC"')
        newest = run_server.index("newest_release_tag")
        verify = run_server.index('object="$(verify_and_rotate_release_tag "$RELEASE_TAG")"')
        assert clone < newest < verify
        # Named only once it is known, and nothing refuses a missing --tag first.
        assert newest < run_server.index('section "Server install: ${RELEASE_TAG}"')
        assert "Name the release" not in run_server[:newest]
        # The key, and allowed_signers from it, are settled before anything is fetched.
        assert run_server.index("trust_server_release_key") < clone
        assert 'SIGNING_KEY="$(server_signing_key)"' in _install_function("trust_server_release_key")

    def test_a_newest_tag_that_fails_verification_is_refused_not_replaced(self):
        run_server = _install_function("run_server")
        verify = run_server[run_server.index('if ! object="$(verify_and_rotate_release_tag "$RELEASE_TAG")"'):]
        refusal = verify[:verify.index("\n    fi\n")]
        assert "--tag" in refusal and "exit 65" in refusal

    def remote(self, tmp_path, listing: str, rc: int = 0):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        calls = tmp_path / "git-calls"
        _stub(bindir, "git", f'printf "%s\\n" "$*" >> "{calls}"\nprintf "{listing}"\nexit {rc}\n')
        program = self.program(
            'REPO_URL="https://example.com/fork.git"',
            _newest_section(INSTALL_SH.read_text()),
            _install_function("newest_remote_release_tag"),
            "newest_remote_release_tag",
        )
        result = subprocess.run([BASH, "-c", program], capture_output=True, text=True, timeout=30,
                                env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"})
        return result, calls.read_text() if calls.exists() else ""

    def test_local_reads_the_newest_tag_from_the_remote(self, tmp_path):
        listing = "".join(f"{i:040x}\\trefs/tags/{name}\\n" for i, name in
                          enumerate(["v0.9.0", "v0.10.0", "v0.10.0-rc1", "v0.2.0"]))
        result, calls = self.remote(tmp_path, listing)
        assert result.returncode == 0, result.stderr
        assert result.stdout == "v0.10.0\n"
        assert calls == "ls-remote --tags --refs https://example.com/fork.git v*\n"

    @pytest.mark.parametrize(("listing", "rc"), [("", 128), ("", 0), ("abc\\trefs/tags/v1.2\\n", 0)])
    def test_local_without_a_release_on_the_remote_says_to_name_one(self, tmp_path, listing, rc):
        result, _ = self.remote(tmp_path, listing, rc)
        assert result.returncode == 1
        assert result.stdout == ""
        assert "--tag" in result.stderr

    def test_local_passes_the_resolved_tag_to_create(self):
        run_local = _install_function("run_local")
        resolve = run_local.index('RELEASE_TAG="$(newest_remote_release_tag)"')
        assert resolve < run_local.index('section "Local install: ${RELEASE_TAG:-')
        assert resolve < run_local.index('create --tag "$RELEASE_TAG"')

    def test_cloud_init_installs_the_newest_release_when_no_tag_is_filled_in(self):
        script = _bootstrap_script()
        assert 'TAG=""' in script
        clone = script.index('git clone --quiet --no-checkout "$REPO_URL" "$SRC"')
        newest = script.index('TAG="$(verified_git tag --list | newest_release_tag)"')
        assert clone < newest < script.index('object="$(verify_and_rotate_release_tag "$TAG")"')


class TestTheProvisionDigest:
    """`provision.sh --digest` names the inputs a run acts on, and a successful
    run records it, so the management role can tell a provision a dead play
    left undone from one already done. Anything that changes what provision.sh
    installs or enables changes the digest; the deployed tag in .env alone
    does not (the checkout's HEAD is what carries a release)."""

    @pytest.fixture
    def stack(self, tmp_path):
        stack = tmp_path / "stack"
        (stack / "src" / ".git").mkdir(parents=True)
        (stack / "src" / ".git" / "HEAD").write_text("1" * 40 + "\n")
        (stack / "host.env").write_text("STORAGE=local\nINGRESS=local\n")
        (stack / ".env").write_text("COMPOSE_PROFILES=\nISTOTA_TAG=v1\n")
        return stack

    def _digest(self, stack: Path) -> str:
        result = subprocess.run(
            ["bash", str(PROVISION), "--digest"], capture_output=True, text=True, timeout=30,
            env={"PATH": os.environ["PATH"], "ISTOTA_STACK_DIR": str(stack),
                 "ISTOTA_MOUNT_DIR": str(stack / "mount")},
        )
        assert result.returncode == 0, result.stderr
        digest = result.stdout.strip()
        assert re.fullmatch(r"[0-9a-f]{64}", digest), result.stdout
        return digest

    def test_it_is_stable(self, stack):
        assert self._digest(stack) == self._digest(stack)

    @pytest.mark.parametrize("change", [
        lambda s: (s / "host.env").write_text("STORAGE=nextcloud\nINGRESS=local\n"),
        lambda s: (s / "rclone.conf").write_text("[nextcloud]\ntype = webdav\n"),
        lambda s: (s / ".env").write_text("COMPOSE_PROFILES=browser\nISTOTA_TAG=v1\n"),
        lambda s: (s / "src" / ".git" / "HEAD").write_text("2" * 40 + "\n"),
    ], ids=["host.env", "rclone.conf", "compose-profiles", "release"])
    def test_an_input_change_changes_it(self, stack, change):
        before = self._digest(stack)
        change(stack)
        assert self._digest(stack) != before

    def test_the_tag_line_alone_does_not(self, stack):
        before = self._digest(stack)
        (stack / ".env").write_text("COMPOSE_PROFILES=\nISTOTA_TAG=v2\nISTOTA_PREVIOUS_TAG=v1\n")
        assert self._digest(stack) == before

    def test_a_successful_run_records_it_last(self):
        """Read before anything runs and recorded at the very end, so a run
        that fails partway leaves no record and the next play provisions
        again."""
        text = PROVISION.read_text()
        assert 'digest="$(inputs_digest)"' in text
        assert text.index('digest="$(inputs_digest)"') < text.index("apt-get update")
        assert text.rindex('"${STACK}/.provisioned"') > text.index("# --- The stack ---")

    def test_a_run_removes_the_old_record_before_it_acts(self):
        """ISSUE-710: a run that died after installing the new checkout's host
        files left the previous release's digest, so a rollback to that release
        read it as provisioned and kept the newer scripts and units."""
        text = PROVISION.read_text()
        removal = text.index('rm -f "${STACK}/.provisioned"')
        assert text.index('digest="$(inputs_digest)"') < removal < text.index("apt-get update")


# An interpreter word: python, python3, python3.N, by path or not, or the
# scripts' own "$PYTHON" variable.
_PYTHON_WORD = re.compile(
    r"""(?:^|[\s;|&(`])(?P<word>(?:\S*/)?(?:python3?(?:\.\d+)?|"?\$\{?PYTHON\}?"?))(?=\s|$)"""
)


def _shipped_host_files() -> list[Path]:
    """Every text file `host/` ships, scripts and the cloud-init and Lima
    provisioning YAML alike: the spike experiments are not installed."""
    files = []
    for path in sorted(HOST.rglob("*")):
        if not path.is_file() or "spike" in path.relative_to(HOST).parts:
            continue
        try:
            path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        files.append(path)
    return files


# Words after which the next word is the command a line runs.
_LAUNCHERS = {"exec", "env", "sudo", "nice", "time", "then", "do", "else", "as_service_user"}


def _in_command_position(before: str) -> bool:
    before = before.rstrip()
    if not before or before.endswith((";", "|", "&", "(", "`", "$(")):
        return True
    last = before.split()[-1]
    # `${drop[@]+"${drop[@]}"} python3 ...` runs python3 behind a prefix.
    return last in _LAUNCHERS or last.endswith("}")


def _unisolated_calls(line: str) -> list[str]:
    """Each interpreter call on ``line`` whose leading options carry neither
    -I nor -P, the two that keep the current directory off ``sys.path``. Only
    a word in command position is a call, not ``[ -x "$PYTHON" ]``,
    ``--python /app/.venv/bin/python`` or a ``${PYTHON}`` in a message."""
    if line.lstrip().startswith("#") or "apt_install" in line or "apt-get" in line:
        return []
    bare = []
    for match in _PYTHON_WORD.finditer(line):
        if not _in_command_position(line[:match.start("word")]):
            continue
        isolated = False
        for token in line[match.end():].split():
            if not token.startswith("-") or token == "-":
                break
            if not token.startswith("--") and ("I" in token[1:] or "P" in token[1:]):
                isolated = True
                break
        if not isolated:
            bare.append(match.group("word"))
    return bare


@pytest.mark.parametrize("line,bare", [
    ("python3 - <<'PY'", True),
    ("python3 <<'PY'", True),
    ('as_service_user "$PYTHON" - a <<\'PY\'', True),
    ("x=$(python3.12 -c 'pass')", True),
    ("python3 \\", True),
    ("python3 -I - a <<'PY'", False),
    ("python3 -IB -c x", False),
    ("python3 -B -I -c x", False),
    ("/app/.venv/bin/python -P -m x", False),
    ('[ -x "$PYTHON" ] || die', False),
    ("uv pip install --python /app/.venv/bin/python x", False),
    ('die "no istota venv at ${PYTHON}"', False),
    ('${drop[@]+"${drop[@]}"} python3 -c x', True),
    ("x=$(curl -s u | python3 -c 'pass')", True),
    ("apt_install ca-certificates python3 iptables", False),
    ("# python3 - in a comment", False),
])
def test_the_isolation_guard_reads_each_form(line, bare):
    assert bool(_unisolated_calls(line)) is bare


def test_every_python_call_in_a_host_file_is_isolated():
    """ISSUE-1064: these run as root (or the service user, outside any
    sandbox), and without -I python puts the operator's current directory
    first on sys.path, so a `json.py` a task planted in its workspace folder
    runs there."""
    files = _shipped_host_files()
    assert {HOST / "istota-stack", HOST / "provision.sh", HOST / "cloud-init.yaml"} <= set(files)
    found = []
    for path in files:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _unisolated_calls(line):
                found.append(f"{path.relative_to(REPO)}:{number}: {line.strip()[:80]}")
    assert found == []
