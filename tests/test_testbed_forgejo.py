"""The Forgejo service's wiring and the scenarios' commands. No Docker.

The server itself is `tests/smoke/test_forgejo_e2e.py`'s. What is here is what
would otherwise only fail behind that marker: the files the overlay binds, the
image pin, and that the commands the scenarios run are the `gitea` skill's.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from cryptography import x509

from testbed import profiles
from testbed import stack as stack_support
from testbed.services import forgejo, gitlab
from tests.smoke import test_forgejo_e2e as scenario

REPO = Path(__file__).resolve().parents[1]
OVERLAY = yaml.safe_load(profiles.FORGEJO_OVERLAY.read_text())


@pytest.fixture
def server(tmp_path):
    return forgejo.serve(tmp_path / "forgejo")


class TestTheService:
    def test_the_certificate_covers_both_readers(self, server):
        """The daemon reaches it as `forgejo`, this process on loopback."""
        parsed = x509.load_pem_x509_certificate(server.cert_file.read_bytes())
        names = parsed.extensions.get_extension_for_class(x509.SubjectAlternativeName).value

        assert "forgejo" in names.get_values_for_type(x509.DNSName)
        assert [str(ip) for ip in names.get_values_for_type(x509.IPAddress)] == ["127.0.0.1"]

    def test_the_key_is_readable_in_the_container_and_by_nobody_else_here(self, server):
        assert stat.S_IMODE(server.key_file.stat().st_mode) == 0o644
        assert stat.S_IMODE(server.key_file.parent.stat().st_mode) == 0o700

    def test_the_config_names_the_server_and_no_token(self, server):
        developer = server.config()["developer"]

        assert developer == {**gitlab.DEVELOPER_CONFIG, "gitea_url": "https://forgejo:3000"}

    def test_it_is_harmless_before_the_stack_is_up(self, server):
        """A failed boot's cleanup reaches these with no server to talk to."""
        server.reset()
        assert "no published port" in server.describe()
        with pytest.raises(forgejo.ForgejoError, match="no published port"):
            server.api("GET", "/version")
        server.close()

    def test_a_failed_admin_command_does_not_print_what_it_wrote(self, server):
        """Its output is where a generated password or a token would be."""
        failed = subprocess.CompletedProcess([], 1, stdout="generated: hunter", stderr="user exists")
        stack = SimpleNamespace(published_port=lambda *a: 1, exec=lambda *a, **k: failed)

        with pytest.raises(forgejo.ForgejoError, match="user exists") as caught:
            server.bind_stack(stack)
        assert "hunter" not in str(caught.value)

    def test_every_token_is_scrubbed_from_a_report(self, server):
        server.credentials = {"admin": "a" * 40, "account": "b" * 40}
        stack = stack_support.Stack(profile=profiles.FORGEJO, args=[], services={"forgejo": server})

        assert stack._scrub("a" * 40 + " " + "b" * 40) == "<forgejo admin> <forgejo account>"


class TestTheOverlay:
    def test_the_image_is_pinned_to_a_digest(self):
        assert re.fullmatch(
            r"codeberg\.org/forgejo/forgejo@sha256:[0-9a-f]{64}", OVERLAY["services"]["forgejo"]["image"])

    def test_it_is_published_on_loopback_alone(self):
        assert OVERLAY["services"]["forgejo"]["ports"] == [f"127.0.0.1::{forgejo.CONTAINER_PORT}"]

    def test_every_variable_it_needs_is_a_file_the_service_made(self, server):
        environment = server.compose_env()
        for overlay in profiles.FORGEJO.compose_overlays:
            for name in re.findall(r"\$\{(\w+):\?", overlay.read_text()):
                path = Path(environment[name])
                assert path.is_file() and os.path.isabs(path), name

    def test_the_server_runs_its_push_hooks(self):
        """Without `exec` a push lands and the server never hears of it, so no
        pull request can be opened from it. Measured on 17.0.5."""
        (mount,) = OVERLAY["services"]["forgejo"]["tmpfs"]
        assert mount.startswith("/var/lib/gitea:") and "exec" in mount.split(":")[1].split(",")

    def test_the_daemon_waits_for_it_and_gets_nothing_else(self):
        """The run contract is the shipped file's: an overlay may not widen it."""
        assert OVERLAY["services"]["daemon"] == {
            "depends_on": {"forgejo": {"condition": "service_healthy"}}}


class TestTheProfile:
    def test_it_keeps_the_shipped_network_sandbox_and_broker(self):
        """`FORGE_CONFIG` turns both off, and a token then travels another way."""
        assert "security" not in profiles.FORGEJO.config
        assert profiles.FORGE_OVERLAY in profiles.FORGEJO.compose_overlays


class TestTheScenariosCommands:
    MARKERS = ("tea pulls create", "tea pulls merge", "commits/$SHA/status", "tea issues close")

    def test_every_recipe_of_the_skill_is_run(self):
        """A block added to the body has to be tried on the server as well."""
        from istota.skills._loader import _BUNDLED_SKILLS_DIR
        from tests.support.fences import fenced_block, fenced_blocks

        body = (_BUNDLED_SKILLS_DIR / "gitea" / "skill.md").read_text()
        assert {fenced_block(body, marker) for marker in self.MARKERS} == set(fenced_blocks(body))
        source = Path(scenario.__file__).read_text()
        for marker in self.MARKERS:
            assert f'recipe("{marker}"' in source, marker

    @pytest.mark.parametrize("marker", MARKERS)
    def test_a_recipe_names_the_scenarios_repository_and_is_valid_shell(self, marker):
        command = scenario.recipe(marker, PR_NUMBER=1)

        assert "owner/repo" not in command
        assert gitlab.CONTAINER_REPOS_DIR not in command
        checked = subprocess.run(["bash", "-n"], input=command, capture_output=True, text=True)
        assert checked.returncode == 0, checked.stderr
