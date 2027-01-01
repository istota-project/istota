"""Layer 4 — the shipped image over an older release's state.

New code against an older `config.toml` is how ISSUE-263 reached production: the
auto-update cron `git reset --hard`s to main without running Ansible, and a
Docker rebuild over a retained volume used to keep the config the entrypoint
wrote on that volume's first boot. ISSUE-368 made that render happen on every
boot, which narrows the Docker case to the window between the image changing and
the container restarting — the assertions below still have their subject, since
this tier runs the image with `--entrypoint /bin/sh` and never re-renders the
planted anchor config. Every other tier renders a fresh config, and a fresh
config is current by definition — so none of them can see this.

One shape, **volume**, from the far anchor in `scripts/upgrade-floor`, roughly
a month back. A second, near shape (`code`, from the merge-base with the
default branch) covered the span the bare-metal auto-update cron crossed, and
went with that cron.

**What is asserted, and what is deliberately not.** Not "reproduces ISSUE-263 as
a doctor FAIL": `resolve_real_bin`'s `IMAGE_BIN` fallback is specifically what
makes the upgrade clean, so that criterion is unreachable against current code,
and that is the fix working rather than a gap in the test. What is asserted is:

  * no `FAIL` on any check — the regression assertion, and the
    one that would go red if a future migration or config rename broke the old
    file. A short exemption list, by name and with its own guard:
    `TestTheUpgradeStaysClean.NOT_ABOUT_THE_UPGRADE`. This is the only tier that
    runs doctor unscoped, so it is the only one where a check about the *host*
    lands inside an assertion about the *upgrade*;
  * `developer.forge_config_drift` reports `WARN` naming both paths on the
    volume shape — the *positive* assertion, and the signal that would have
    named ISSUE-263's condition out loud;
  * on the volume shape, that migrations applied over the old database and that
    `db_relocate` is idempotent when re-run.

And because "no FAIL" is trivially satisfied by a run where every interesting
check `SKIP`ped — the spec's own "a doctor assertion must name the environment
that makes its checks run" — the shape asserts first that the developer checks
actually ran.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
import tomllib
import uuid

import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from istota.lib import toml_write
from istota.rooms.egress import job_digest

from ..support import upgrade
from ..support.upgrade import Anchor
from .conftest import REPO, BuiltImage, require_docker

pytestmark = pytest.mark.image

# Long enough for `istota init` to run every migration over a month-old
# database on an emulated build, and no longer.
RUN_TIMEOUT = 600

# Which shapes this run covers, and where each starts. Both come from the
# environment so `scripts/test-upgrade.sh` can set them without this file
# growing a second argument-parsing surface — the same way `ISTOTA_IMAGE_TAG`
# already lets the driver hand the tier a pre-built image.
SHAPES = ("volume",)

# Scripts bind-mounted into the container. A directory rather than inline
# `python -c`, because the relocation seed has to import istota and a one-liner
# carrying that through two levels of shell quoting is unreadable and easy to
# get subtly wrong.
SEED_DIR = Path(__file__).parent / "seed"

# What the drift WARN must name: (the stale configured path, the path the
# wrapper will actually exec). **Literals, not imports.** Reading these from
# `forge_bin.FALLBACK_BIN` / `IMAGE_BIN` would take the oracle from the same
# constants `check_forge_config_drift` computes the message from, so moving the
# shipped location and the constant together keeps this green while the warning
# names a path no old `config.toml` ever contained. That is the spec's
# independent-witness rule — "a witness whose oracle vanishes along with its
# subject is not a witness" — and it is the shape that made Stage 5's tier green
# on the literal ISSUE-263 configuration.
#
# The left column is the dataclass default an old release left standing; the
# right is where `docker/istota/Dockerfile` installs the real binaries.
EXPECTED_DRIFT_PATHS = {
    "gh": ("/usr/local/bin/gh", "/usr/local/lib/istota_forge/gh"),
    "glab": ("/usr/local/bin/glab", "/usr/local/lib/istota_forge/glab"),
}


def selected_shapes() -> tuple[str, ...]:
    raw = os.environ.get("ISTOTA_UPGRADE_SHAPES", "").strip()
    if not raw:
        return SHAPES
    chosen = tuple(part.strip() for part in raw.split(",") if part.strip())
    unknown = [shape for shape in chosen if shape not in SHAPES]
    assert not unknown, f"unknown upgrade shape(s) {unknown}; known: {list(SHAPES)}"
    return chosen


def anchor_for(shape: str) -> Anchor:
    """Where this shape upgrades from.

    The shape and the anchor are separate inputs with a default pairing, not one
    input wearing two hats. `--shape volume` from the floor is the pairing worth
    running before a release, but reproducing a specific report means pointing
    either shape at a specific ref — which is what `ISTOTA_UPGRADE_FROM`
    (`--from`) is for, and it overrides the default for whichever shapes run.
    """
    override = os.environ.get("ISTOTA_UPGRADE_FROM", "").strip()
    if override:
        return upgrade.resolve_anchor(REPO, ref=override)
    return upgrade.resolve_anchor(REPO, floor=(shape == "volume"))


def require_the_anchor_predates(anchor: Anchor, already: bool, what: str) -> None:
    """A witness about a change needs an anchor from before that change.

    The floor predates every change this file witnesses, so a floor that
    already has `what` fails: the witness would observe nothing. A later
    `--from` anchor, such as the most recent release (ISSUE-1344), may
    legitimately have it, and then the witness is skipped, the way
    `test_the_migrated_database_gained_the_tables_head_declares` skips when no
    table is new.
    """
    if not already:
        return
    floor = upgrade.resolve_anchor(REPO, floor=True)
    assert anchor.commit != floor.commit, (
        f"the floor {floor.ref} already has {what}, so this witness observes "
        f"nothing; the floor needs to move back"
    )
    pytest.skip(
        f"{anchor.ref} already has {what}, so there is nothing to witness from "
        f"it; the floor ({floor.ref}) carries this one"
    )


@dataclass(frozen=True)
class UpgradeResult:
    """One release's artifacts, and what the new image said about them."""

    shape: str
    anchor: Anchor
    config_dir: Path
    db_dir: Path
    init: subprocess.CompletedProcess
    doctor: list[dict]
    # Rows in `tasks` immediately after `istota init`, captured here because
    # later tests in the same class mutate this database.
    task_rows: int

    def named(self, prefix: str) -> list[dict]:
        return [row for row in self.doctor if row["name"].startswith(prefix)]

    def statuses(self, prefix: str) -> set[str]:
        return {row["status"] for row in self.named(prefix)}

    def report(self) -> str:
        """Every non-ok line, for an assertion message worth reading."""
        lines = [
            f"{row['name']}: {row['status']} — {row.get('detail', '')}"
            for row in self.doctor
            if row["status"] != "ok"
        ]
        return "\n".join(lines) or "(every check reported ok)"


def _docker_run(
    image: BuiltImage,
    config_dir: Path,
    db_dir: Path,
    argv: list[str],
    *,
    timeout: int = RUN_TIMEOUT,
    mounts: list[tuple[Path, str]] | None = None,
    shared_dir: Path | None = None,
) -> subprocess.CompletedProcess:
    """The new image over the old release's directories.

    `/mnt/shared` and `/data/repos` are tmpfs rather than absent, because
    `check_mount_liveness` reports a configured-but-unmounted workspace as
    `FAIL` — correctly: a dropped rclone mount leaves exactly an empty
    directory. A tmpfs is a real mount point, which is the same accommodation
    the old lean compose file made for the smoke tier. `shared_dir` swaps that
    tmpfs for a host directory where a test needs state to survive between two
    runs, which the relocation test does.

    Output is scrubbed. `/data/config/config.toml` in this container carries the
    forge token and two passwords from `render_env`, every assertion below
    interpolates stdout and stderr into its message, and pytest renders
    `CompletedProcess.args` into the report on failure — the same three paths
    `tests/image/conftest.py:run_in` was fixed for. Fabricated values today; the
    rule is what keeps that true.
    """
    require_docker()
    cmd = [
        "docker", "run", "--rm",
        "--entrypoint", "/bin/sh",
        "-v", f"{config_dir}:/data/config",
        "-v", f"{db_dir}:/data/db",
        "--tmpfs", "/data/repos",
    ]
    if shared_dir is not None:
        cmd += ["-v", f"{shared_dir}:/mnt/shared"]
    else:
        cmd += ["--tmpfs", "/mnt/shared"]
    for host, container in mounts or []:
        cmd += ["-v", f"{host}:{container}:ro"]
    if image.platform:
        cmd += ["--platform", image.platform]
    cmd.append(image.tag)
    cmd += argv

    secrets = upgrade.render_env(nextcloud_url="placeholder")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        # `TimeoutExpired.__str__` embeds the raw argv in the traceback.
        pytest.fail(
            f"`docker run` timed out after {timeout}s: "
            f"{upgrade._scrub(' '.join(cmd), secrets)}",
            pytrace=False,
        )
    return subprocess.CompletedProcess(
        args=[upgrade._scrub(part, secrets) for part in cmd],
        returncode=result.returncode,
        stdout=upgrade._scrub(result.stdout or "", secrets),
        stderr=upgrade._scrub(result.stderr or "", secrets),
    )


def _istota(*args: str) -> str:
    """The shipped console script, against the old config, as one shell word."""
    quoted = " ".join(args)
    return f"istota -c {upgrade.CONTAINER_CONFIG} {quoted}"


def _perform_upgrade(
    shape: str, image: BuiltImage, tmp_path: Path, platform: str
) -> UpgradeResult:
    if shape not in selected_shapes():
        pytest.skip(f"shape {shape!r} not selected (ISTOTA_UPGRADE_SHAPES)")
    anchor = anchor_for(shape)

    # The anchor's own emptiness guard, the counterpart to
    # `test_the_schema_moved_at_all`. An anchor that is HEAD (`--from HEAD`)
    # runs HEAD's own config writer to produce the config HEAD's image is
    # tested against, and every assertion is trivially true. Skipped rather than
    # passed, because a green run that compared a tree with itself is worse
    # than no run: it is the same silent non-execution `scripts/test-linux.sh`
    # grew a post-condition for, and this driver has one too.
    head = upgrade.resolve_anchor(REPO, ref="HEAD")
    if anchor.commit == head.commit:
        pytest.skip(
            f"the {shape} shape's anchor is HEAD itself ({anchor.short}), so "
            f"this run would upgrade a tree from itself and assert nothing. "
            f"Pass --from or --from-floor to name an older release."
        )

    env = upgrade.render_env(nextcloud_url="placeholder")

    captured = upgrade.capture_config(
        repo=REPO,
        anchor=anchor,
        image=image.tag,
        env=env,
        platform=platform,
        refresh=bool(os.environ.get("ISTOTA_UPGRADE_REFRESH")),
    )

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shutil.copy2(captured, config_dir / "config.toml")
    # The entrypoint seeds this on first boot and `_user_is_web_admin` fails
    # closed without it. Part of what a retained volume carries forward.
    (config_dir / "admins").write_text(f"{env['USER_NAME']}\n")

    db_dir = tmp_path / "db"
    db_dir.mkdir()
    if shape == "volume":
        # A database as the floor release created it, so `istota init` has a
        # month of migrations to apply rather than an empty file to populate.
        upgrade.build_anchor_db(REPO, anchor.commit, db_dir / "istota.db")

    init = _docker_run(image, config_dir, db_dir, ["-c", _istota("init")])
    assert init.returncode == 0, (
        f"[{shape}] `istota init` failed over {anchor.ref}'s state (exit "
        f"{init.returncode}). This is the upgrade itself failing, before any "
        f"check ran.\n--- stdout ---\n{init.stdout}\n--- stderr ---\n{init.stderr}"
    )

    probe = _docker_run(image, config_dir, db_dir, ["-c", _istota("doctor", "--json")])
    # The exit code is deliberately not asserted here: `doctor.exit_code` is
    # non-zero on any FAIL, and naming *which* check failed is far more useful
    # than "it exited 1". `render_json` emits valid JSON either way.
    try:
        results = json.loads(probe.stdout or "[]")
    except ValueError:
        pytest.fail(
            f"[{shape}] `istota doctor --json` printed no JSON (exit "
            f"{probe.returncode})\n--- stdout ---\n{probe.stdout}\n"
            f"--- stderr ---\n{probe.stderr}",
            pytrace=False,
        )

    # Read now, while the database is still exactly what `istota init` left.
    counted = _docker_run(
        image,
        config_dir,
        db_dir,
        [
            "-c",
            "python -c \"import sqlite3;"
            "print(sqlite3.connect('/data/db/istota.db')"
            ".execute('SELECT count(*) FROM tasks').fetchone()[0])\"",
        ],
    )
    assert counted.returncode == 0, (
        f"[{shape}] could not read the upgraded database back\n"
        f"--- stderr ---\n{counted.stderr}"
    )

    # The receipt the driver's post-condition reads. Written only once a shape
    # has actually captured a release, booted the image over it and run doctor
    # — so a session where every shape skipped leaves it empty, and
    # `scripts/test-upgrade.sh` refuses to call that a clean run.
    #
    # A file rather than an exit code because skipping is a *legitimate* answer
    # here (a near anchor equal to HEAD, a shape not selected), and pytest's own
    # counts cannot tell "skipped because there was nothing to do" from
    # "skipped because the harness broke".
    receipt = os.environ.get("ISTOTA_UPGRADE_RECEIPT")
    if receipt:
        with open(receipt, "a", encoding="utf-8") as handle:
            handle.write(f"{shape} {anchor.ref} {anchor.short}\n")

    return UpgradeResult(
        shape=shape,
        anchor=anchor,
        config_dir=config_dir,
        db_dir=db_dir,
        init=init,
        doctor=results,
        task_rows=int(counted.stdout.strip()),
    )


@pytest.fixture(scope="session")
def current_config_doctor(istota_image, tmp_path_factory) -> list[dict]:
    """`doctor --json` over a config rendered from the working tree.

    The drift control. Depends on no shape and no anchor, so it runs whichever
    shapes were selected.
    """
    root = tmp_path_factory.mktemp("upgrade-current")
    config_dir = root / "config"
    upgrade.render_current_config(config_dir)
    db_dir = root / "db"
    db_dir.mkdir()

    probe = _docker_run(
        istota_image, config_dir, db_dir, ["-c", _istota("doctor", "--json")]
    )
    try:
        return json.loads(probe.stdout or "[]")
    except ValueError:
        pytest.fail(
            f"`istota doctor --json` printed no JSON for the control config "
            f"(exit {probe.returncode})\n--- stdout ---\n{probe.stdout}\n"
            f"--- stderr ---\n{probe.stderr}",
            pytrace=False,
        )


@pytest.fixture(scope="session")
def volume_upgrade(istota_image, platform, tmp_path_factory) -> UpgradeResult:
    return _perform_upgrade(
        "volume", istota_image, tmp_path_factory.mktemp("upgrade-volume"), platform
    )


class TestTheAssertionsHaveASubject:
    """Before anything else: the checks this tier cares about actually ran.

    `_dev_gate` and `_forge_token_gate` turn every `developer.*` result into a
    `SKIP` when the skill is off or has no token, and a tier asserting "no FAIL"
    over a set of SKIPs is green against any image at all. This spec has found
    that shape at every layer it built; here it gets its own test rather than a
    comment.
    """

    @pytest.mark.parametrize("shape", SHAPES)
    def test_the_doctor_run_produced_results(self, shape, request):
        result = request.getfixturevalue(f"{shape}_upgrade")
        assert result.doctor, "`istota doctor --json` returned an empty list"

    @pytest.mark.parametrize("shape", SHAPES)
    def test_the_forge_checks_were_not_skipped(self, shape, request):
        result = request.getfixturevalue(f"{shape}_upgrade")
        drift = result.named("developer.forge_config_drift")
        assert drift, "developer.forge_config_drift produced no results at all"
        assert result.statuses("developer.forge_config_drift") != {"skip"}, (
            f"[{shape}] every forge check SKIPped, so 'no FAIL' below asserts "
            f"nothing. The captured config from {result.anchor.ref} has the "
            f"developer skill off or no token:\n"
            + "\n".join(f"  {row['name']}: {row.get('detail', '')}" for row in drift)
        )


class TestTheUpgradeStaysClean:
    """The regression assertion, in both shapes."""

    #: Checks whose FAIL is a property of *this tier's container* rather than of
    #: the upgrade, and which the "no FAIL" assertion below therefore excludes.
    #:
    #: Every other tier that runs doctor against the image passes
    #: `--scope image`, which filters a DEPLOYMENT-scoped check out before it is
    #: invoked. This one deliberately runs unscoped, because the drift it exists
    #: to catch lives in the deployment-scoped checks — so it is the one place a
    #: check about the *host* lands inside an assertion about the *upgrade*.
    #:
    #: `security.sandbox_effective` is the first such check. It reports whether
    #: bubblewrap can actually create a namespace here, and `_docker_run` boots a
    #: bare `docker run` with no `security_opt`, so the answer is a correct FAIL
    #: on every image including a perfectly good one — the same condition
    #: `docker/docker-compose.yml` ships with (ISSUE-381). Granting the
    #: container `seccomp:unconfined` and `systempaths=unconfined` to make it
    #: green would weaken the container to satisfy an assertion about something
    #: else, and softening the check itself is the failure `doctor.py`'s scope
    #: comment warns about.
    #:
    #: `security.skill_model_credential.value` is the second, and the same
    #: category (ISSUE-503). It answers whether the daemon holds one of
    #: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or `CLAUDE_CODE_OAUTH_TOKEN`
    #: to inject into `code_review`'s subprocess. `_docker_run` passes no `-e`
    #: for any of the three and has no reason to, so the answer is a correct
    #: FAIL on every image in this tier on every machine — a statement about
    #: the container's environment, not about the upgrade.
    #:
    #: Passing a dummy credential instead was rejected twice over. It would
    #: make the check report `ok` about a variable this file had just set,
    #: which asserts nothing that could ever fail — the shape
    #: `.claude/rules/testbed.md` catalogues as a probe indistinguishable from
    #: a no-op. And a credential-shaped value in `docker run` argv is readable
    #: from `ps` by any other user on the host, which is the rule `_docker_run`
    #: and `capture_release_config` are both already written around.
    #:
    #: Nothing is lost by excluding it. `security.skill_model_credential` emits
    #: two results and only `.value` reads the environment; `.wiring` is the
    #: drift guard — the one that catches `SKILL_MODEL_CALLERS` naming a
    #: renamed skill — and it stays inside the no-FAIL assertion. `.value` is
    #: emitted only when `.wiring` resolved a live caller, so if that wiring
    #: breaks the row disappears and `test_the_excluded_checks_still_ran`
    #: below goes red. The exclusion is watched from both sides.
    #:
    #: `nextcloud.connection` is the third. The anchor config is rendered from
    #: `render_env(nextcloud_url="placeholder")`, with `capture_config` pointing
    #: `NC_INTERNAL_URL` at a stub that is gone by the time doctor runs, so the
    #: `[nextcloud] url` the old entrypoint wrote names either no http(s) URL,
    #: which the check FAILs before any request, or a server that is not there.
    #: A release whose config `istota setup` wrote names
    #: `upgrade.SETUP_NEXTCLOUD_URL`, which no container serves either.
    #: Each is a fact about the tier's stand-in config, not about the
    #: upgrade. The check still runs, which `test_the_excluded_checks_still_ran`
    #: watches.
    #:
    #: An exclusion by name, never by scope or by status: a DEPLOYMENT-wide
    #: exemption would discard the drift findings that are this tier's subject.
    NOT_ABOUT_THE_UPGRADE = (
        "security.sandbox_effective",
        "security.skill_model_credential.value",
        "nextcloud.connection",
    )

    #: `models.cli_auth` FAILs when a CLI brain is reachable and the process
    #: holds no Claude Code credential at all, which is this container for the
    #: reason `.value` above is: no `-e` carries one. An older release ran with
    #: `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` in its environment, and
    #: the check derives a mode from either. Exempt on that one detail only, so
    #: its other FAILs (a `.credentials.json` an older entrypoint wrote, under
    #: "api_key") still count.
    NO_CREDENTIAL = ("models.cli_auth", "the claude CLI cannot run: no Claude Code credential")

    @classmethod
    def _not_about_the_upgrade(cls, row) -> bool:
        if row["name"] in cls.NOT_ABOUT_THE_UPGRADE:
            return True
        name, detail = cls.NO_CREDENTIAL
        return row["name"] == name and str(row.get("detail", "")).startswith(detail)

    @pytest.mark.parametrize("shape", SHAPES)
    def test_no_check_fails(self, shape, request):
        result = request.getfixturevalue(f"{shape}_upgrade")
        failed = [
            row
            for row in result.doctor
            if row["status"] == "fail" and not self._not_about_the_upgrade(row)
        ]
        assert not failed, (
            f"[{shape}] upgrading from {result.anchor.ref} "
            f"({result.anchor.short}) left {len(failed)} failing check(s). "
            f"A config key renamed between releases surfaces here, and the fix "
            f"is a migration in config.py rather than a change to this test.\n"
            + result.report()
        )

    @pytest.mark.parametrize("shape", SHAPES)
    def test_the_excluded_checks_still_ran(self, shape, request):
        """An exclusion nothing watches is an exclusion that quietly widens.

        `NOT_ABOUT_THE_UPGRADE` is a name list, so a rename or a deletion in
        `doctor.CHECKS` would leave it exempting nothing while still reading as
        a considered exception — and the next reader would take the assertion
        above to be narrower than it is. This requires each excluded name to be
        a check that actually produced a result in this run.

        Only presence, deliberately not a status. If somebody later grants the
        container the two `security_opt` settings, the row turns `ok`, the
        exclusion becomes harmless rather than wrong, and this still passes.
        """
        result = request.getfixturevalue(f"{shape}_upgrade")
        reported = {row["name"] for row in result.doctor}
        excluded = (*self.NOT_ABOUT_THE_UPGRADE, self.NO_CREDENTIAL[0])
        missing = [n for n in excluded if n not in reported]
        assert not missing, (
            f"[{shape}] excluded from the no-FAIL assertion but absent from the "
            f"doctor run: {missing}. Either the check was renamed or removed, or "
            f"it is being filtered before invocation — in both cases the "
            f"exclusion above is exempting nothing.\n" + result.report()
        )

    @pytest.mark.parametrize("shape", SHAPES)
    def test_the_forge_binaries_resolve(self, shape, request):
        """The ISSUE-263 shape itself: the wrapper's exec target exists.

        Distinct from the drift check below, and that split is the point —
        resolution succeeds *because* of the `IMAGE_BIN` fallback, which is
        exactly what hides the stale config from a single combined check.
        """
        result = request.getfixturevalue(f"{shape}_upgrade")
        binaries = result.named("developer.forge_binaries")
        assert binaries, "developer.forge_binaries produced no results"
        # No old state has the Gitea/Forgejo account that `tea` is checked for.
        assert {row["name"]: row["status"] for row in binaries} == {
            "developer.forge_binaries.gh": "ok",
            "developer.forge_binaries.glab": "ok",
            "developer.forge_binaries.tea": "skip",
        }, (
            f"[{shape}] the wrapper would exec a path that does not exist:\n"
            + "\n".join(
                f"  {row['name']}: {row['status']} — {row.get('detail', '')}"
                for row in binaries
            )
        )


class TestTheRetainedVolumeStillReportsItsDrift:
    """The positive assertion — the signal ISSUE-263 never had.

    A retained volume keeps a `config.toml` written before the image shipped the
    forge binaries. The deployment *works*, because resolution falls back to
    `IMAGE_BIN`. What it has lost is the property that its config file describes
    it, and this is the check that says so out loud.

    A release whose own config already names the forge paths has nothing to
    drift: `istota setup` writes `gh_bin_path` at the image's location. A
    `--from` anchor like that (any release from the config-as-input change on,
    ISSUE-1344) skips both tests here. The floor never does: it must predate
    the forge paths (`tests/test_upgrade_harness.py` holds it there), so a floor
    config naming them stays a failure rather than a skip.
    """

    @staticmethod
    def _skip_without_a_subject(result: UpgradeResult) -> None:
        config = tomllib.loads((result.config_dir / "config.toml").read_text())
        developer = config.get("developer", {})
        named = sorted(key for key in ("gh_bin_path", "glab_bin_path") if developer.get(key))
        require_the_anchor_predates(
            result.anchor, bool(named), f"a config naming {named}, so no stale path to warn about"
        )

    def test_drift_is_warned_about(self, volume_upgrade):
        self._skip_without_a_subject(volume_upgrade)
        statuses = volume_upgrade.statuses("developer.forge_config_drift")
        assert "warn" in statuses, (
            f"upgrading from {volume_upgrade.anchor.ref} reported no drift. "
            f"Either the floor now renders gh_bin_path — in which case the "
            f"assertion has no subject and the floor needs to move back — or "
            f"the drift check stopped seeing a stale config, which is the "
            f"signal ISSUE-263 was missing.\n" + volume_upgrade.report()
        )

    def test_it_names_both_paths(self, volume_upgrade):
        """A WARN that does not name where to look is not a remedy.

        Both halves matter: the configured path is what an operator greps for in
        `config.toml`, and the resolved one is what the wrapper actually execs.
        """
        self._skip_without_a_subject(volume_upgrade)
        warned = [
            row
            for row in volume_upgrade.named("developer.forge_config_drift")
            if row["status"] == "warn"
        ]
        assert warned, "no drift WARN to inspect"
        for row in warned:
            name = row["name"].rsplit(".", 1)[-1]
            detail = row.get("detail", "")
            assert name in EXPECTED_DRIFT_PATHS, (
                f"a config from before {name}_bin_path cannot name it, so its "
                f"default is not drift: {detail!r}"
            )
            configured, resolved = EXPECTED_DRIFT_PATHS[name]
            assert configured in detail, (
                f"{row['name']} does not name the configured path "
                f"{configured}: {detail!r}"
            )
            assert resolved in detail, (
                f"{row['name']} does not name the path the wrapper will exec "
                f"{resolved}: {detail!r}"
            )
            assert row.get("remedy"), f"{row['name']} warns with no remedy"

    def test_a_current_config_does_not_drift(self, current_config_doctor):
        """The control for the assertion above.

        Without it, a drift check that warned unconditionally would satisfy the
        test above just as well.

        Deliberately not tied to a shape or an anchor. The first version used
        the code shape, which meant the control skipped on exactly the run the
        spec names for verifying this stage — `--from-floor --shape volume`
        selects only the volume shape — so the positive assertion ran with its
        control silently absent. It also made `--from-floor --shape both` red on
        a healthy tree, because `--from` overrides the anchor for *every*
        selected shape and the floor drifts by design.

        This writes today's config with the current `istota setup` renderer and
        asserts the same check reports `ok` on it. Always runs, whatever was
        selected.
        """
        # `tea` waits for a connected Gitea/Forgejo account, and there is none here.
        statuses = {
            row["status"]
            for row in current_config_doctor
            if row["name"].startswith("developer.forge_config_drift")
            and row["name"] != "developer.forge_config_drift.tea"
        }
        assert statuses, "developer.forge_config_drift produced no results"
        assert statuses == {"ok"}, (
            "a freshly rendered config drifted, which it cannot legitimately "
            "do: istota setup writes gh_bin_path at the path this image "
            "installs. Either the image moved the binaries without moving the "
            "setup default, or the drift check warns unconditionally — in which case "
            "the assertion above proves nothing.\n"
            + "\n".join(
                f"  {row['name']}: {row['status']} — {row.get('detail', '')}"
                for row in current_config_doctor
                if row["name"].startswith("developer.forge_config_drift")
            )
        )


class TestTheOldDatabaseSurvives:
    """Migrations over a month-old schema, and a replayable relocation."""

    def test_the_schema_moved_at_all(self, volume_upgrade):
        """Otherwise the migration assertions below have nothing to observe."""
        recorded = upgrade.anchor_schema_digest(REPO, volume_upgrade.anchor.commit)
        current = upgrade.schema_digest((REPO / "schema.sql").read_text())
        require_the_anchor_predates(
            volume_upgrade.anchor, recorded == current, "the working tree's schema.sql"
        )
        assert recorded != current, (
            f"{volume_upgrade.anchor.ref}'s schema.sql is identical to the "
            f"working tree's, so `istota init` migrated nothing and the "
            f"assertions below are vacuous."
        )

    def test_the_migrated_database_gained_the_tables_head_declares(
        self, volume_upgrade, istota_image
    ):
        """The migration witness — asserted against the container's file.

        The test above compares two git blobs and never touches the database;
        the row count below counts rows the harness itself seeded. Both stay
        green if `istota init` migrated nothing at all — if it opened a
        different `db_path`, or if the migration step silently no-opped. What
        makes "migrations applied over the old database" an assertion is naming
        something that must be in the upgraded file and cannot have come from
        the seed: a table HEAD's schema declares and the anchor's does not.
        """
        expected = upgrade.tables_added_since(REPO, volume_upgrade.anchor.commit)
        if not expected:
            pytest.skip(
                f"{volume_upgrade.anchor.ref}'s schema declares the same tables "
                f"as HEAD, so there is no new table to witness"
            )

        listed = _docker_run(
            istota_image,
            volume_upgrade.config_dir,
            volume_upgrade.db_dir,
            [
                "-c",
                "python -c \"import sqlite3;"
                "print(' '.join(r[0] for r in sqlite3.connect('/data/db/istota.db')"
                ".execute(\\\"SELECT name FROM sqlite_master WHERE type='table'\\\")))\"",
            ],
        )
        assert listed.returncode == 0, (
            f"could not list the migrated database's tables\n"
            f"--- stderr ---\n{listed.stderr}"
        )
        present = set(listed.stdout.split())
        missing = expected - present
        assert not missing, (
            f"`istota init` over {volume_upgrade.anchor.ref}'s database did not "
            f"create {sorted(missing)}, which HEAD's schema.sql declares and "
            f"{volume_upgrade.anchor.ref}'s does not. The upgrade ran and the "
            f"schema did not move with it."
        )

    def test_group_management_schema_is_present(self, volume_upgrade, istota_image):
        checked = _docker_run(
            istota_image, volume_upgrade.config_dir, volume_upgrade.db_dir,
            ["-c", "python - <<'PY'\n"
             "import sqlite3\n"
             "conn = sqlite3.connect('/data/db/istota.db')\n"
             "columns = {r[1]: r for r in conn.execute('PRAGMA table_info(groups)')}\n"
             "assert columns['revision'][2:5] == ('INTEGER', 1, '0')\n"
             "assert {r[1] for r in conn.execute('PRAGMA table_info(group_events)')} == "
             "{'id', 'group_id', 'actor_id', 'event_type', 'subject_user_id', 'details_json', 'created_at'}\n"
             "assert [r[2] for r in conn.execute('PRAGMA index_info(idx_group_events_group)')] == ['group_id', 'id']\n"
             "PY"],
        )
        assert checked.returncode == 0, checked.stderr

    def test_the_seeded_rows_survived_the_migration(self, volume_upgrade):
        """A migration that drops the table it is migrating also reports success.

        `istota init` exiting 0 is asserted in the fixture; that it left the old
        rows in place is a different question, and it is the one an operator
        cares about.

        The count is taken in the fixture, immediately after `istota init`, not
        here. Three tests in this class mutate the same session-scoped
        `db_dir` — a second `init`, and two `db_relocate` runs — so reading it
        at test time made the assertion depend on declaration order, which
        `-p randomly`, `--ff` or a `-k` selection all reorder. The repo's rule
        is that new tests must be order-independent.
        """
        assert volume_upgrade.task_rows >= upgrade._SEED_TASKS, (
            f"the floor database held {upgrade._SEED_TASKS} tasks before the "
            f"upgrade and holds {volume_upgrade.task_rows} after it"
        )

    def test_init_is_idempotent(self, volume_upgrade, istota_image):
        """The auto-update cron reruns it on every restart."""
        again = _docker_run(
            istota_image,
            volume_upgrade.config_dir,
            volume_upgrade.db_dir,
            ["-c", _istota("init")],
        )
        assert again.returncode == 0, (
            f"a second `istota init` over the migrated database failed (exit "
            f"{again.returncode})\n--- stdout ---\n{again.stdout}\n"
            f"--- stderr ---\n{again.stderr}"
        )

    def test_db_relocate_actually_relocates_and_is_idempotent(
        self, volume_upgrade, istota_image, tmp_path
    ):
        """It runs on the upgrade path and must survive being replayed.

        `db_relocate` moved the per-user module databases off the Nextcloud
        mount. It is a one-time migrator that any restart can re-enter, and a
        second run that reported failure would look like a broken upgrade.

        **A legacy database has to exist for this to assert anything.** The
        first version of this test ran the migrator twice against a container
        whose `/mnt/shared` was an empty tmpfs, so `relocate_module` returned
        `no_source` for every user and module and both runs exited 0 having
        done nothing — green whether or not relocation works at all. That is
        the "control that cannot fail" shape this spec has found at every
        layer.

        The source is placed through `db_relocate.legacy_db_path` rather than
        by a path spelled out here, so what the test seeds is by construction
        what the product considers legacy.
        """
        module = "feeds"
        shared = tmp_path / "shared"
        shared.mkdir()

        seeded = _docker_run(
            istota_image,
            volume_upgrade.config_dir,
            volume_upgrade.db_dir,
            ["-c", f"ISTOTA_CONFIG_PATH={upgrade.CONTAINER_CONFIG} python /seed/seed.py"],
            mounts=[(SEED_DIR, "/seed")],
            shared_dir=shared,
        )
        assert seeded.returncode == 0, (
            f"could not seed a legacy {module} database\n"
            f"--- stdout ---\n{seeded.stdout}\n--- stderr ---\n{seeded.stderr}"
        )
        legacy = seeded.stdout.strip().splitlines()[-1]
        assert legacy, "the seed script printed no path"

        script = (
            # `db_relocate.main` takes no `-c`; it calls `load_config()` bare,
            # which reads `ISTOTA_CONFIG_PATH`. Passing `-c` would be an
            # argparse error that reads as a failed relocation.
            f"ISTOTA_CONFIG_PATH={upgrade.CONTAINER_CONFIG} "
            "python -m istota.maintenance.db_relocate"
        )
        first = _docker_run(
            istota_image,
            volume_upgrade.config_dir,
            volume_upgrade.db_dir,
            ["-c", script],
            shared_dir=shared,
        )
        assert first.returncode == 0, (
            f"the first db_relocate failed\n--- stdout ---\n{first.stdout}\n"
            f"--- stderr ---\n{first.stderr}"
        )
        assert "relocated" in first.stderr, first.stderr
        assert "0 relocated" not in first.stderr, (
            "db_relocate reported nothing to move over a seeded legacy database. "
            "Either the seed did not land where the product looks, or relocation "
            "is not happening — and this test cannot tell the difference from a "
            "clean run unless it checks.\n"
            f"seeded at: {legacy}\n--- stdout ---\n{first.stdout}\n"
            f"--- stderr ---\n{first.stderr}"
        )

        second = _docker_run(
            istota_image,
            volume_upgrade.config_dir,
            volume_upgrade.db_dir,
            ["-c", script],
            shared_dir=shared,
        )
        assert second.returncode == 0, (
            "db_relocate is not replayable: the second run failed over the state "
            f"the first one left\n--- stdout ---\n{second.stdout}\n"
            f"--- stderr ---\n{second.stderr}"
        )
        assert "0 relocated" in second.stderr, (
            "the second db_relocate moved something again. It is a one-time "
            "migrator that any restart re-enters; moving twice means the first "
            "run left a source behind.\n"
            f"--- stderr ---\n{second.stderr}"
        )


class TestLocationSharingUpgrade:
    def test_request_rebuild_and_grant_cleanup_in_the_image(
        self, volume_upgrade, istota_image, tmp_path,
    ):
        # The floor predates the request ledger. This last pre-sharing release
        # exercises its constrained-table rebuild with every existing kind.
        anchor = upgrade.resolve_anchor(REPO, ref="v0.45.0")
        db_dir = tmp_path / "db"
        path = upgrade.build_anchor_db(REPO, anchor.commit, db_dir / "istota.db")
        with sqlite3.connect(path) as conn:
            assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='location_share_grants'").fetchone()
        seeded = _docker_run(istota_image, volume_upgrade.config_dir, db_dir,
                             ["-c", "python /seed/location_state.py seed /data/db/istota.db"],
                             mounts=[(SEED_DIR, "/seed")])
        assert seeded.returncode == 0, seeded.stdout + seeded.stderr
        for _ in range(2):
            migrated = _docker_run(istota_image, volume_upgrade.config_dir, db_dir,
                                   ["-c", _istota("init")])
            assert migrated.returncode == 0, migrated.stdout + migrated.stderr
            observed = _docker_run(istota_image, volume_upgrade.config_dir, db_dir,
                                   ["-c", "python /seed/location_state.py witness /data/db/istota.db"],
                                   mounts=[(SEED_DIR, "/seed")])
            assert observed.returncode == 0, observed.stdout + observed.stderr
            assert json.loads(observed.stdout) == {
                "retained_kinds": ["purchase", "recovery_fill", "relay_question", "room_post", "self_send", "side_whisper"],
                "constraints": True, "cleanup": True,
            }


class TestRoomIdentityUpgrade:
    def test_offline_room_upgrade_preserves_history_and_is_replayable(
        self, volume_upgrade, istota_image, tmp_path,
    ):
        """Run the shipped offline command over retained pre-mint room data.

        The workspace is local here; the DAV MOVE contract is exercised by the
        full tier. No daemon or sibling web container runs during this window.
        """
        config_dir = tmp_path / "config"
        shutil.copytree(volume_upgrade.config_dir, config_dir)
        config_file = config_dir / "config.toml"
        config = tomllib.loads(config_file.read_text())
        config["workspace_path"] = "/mnt/shared"
        config.pop("nextcloud_mount_path", None)
        config.pop("workspace_mount_path", None)
        config["nextcloud"]["url"] = ""
        config_file.write_text(toml_write.dumps(config))
        db_dir = tmp_path / "db"
        path = upgrade.build_anchor_db(REPO, volume_upgrade.anchor.commit, db_dir / "istota.db")
        with sqlite3.connect(path) as conn:
            conn.execute("INSERT INTO rooms(token,user_id,origin,name) VALUES ('upgradetoken','upgradeuser','talk','Retained room')")
            conn.execute("INSERT INTO room_bindings(room_token,surface,surface_ref) VALUES ('upgradetoken','talk','upgradetoken')")
            conn.execute("INSERT INTO messages(room_token,role,body,origin_surface) VALUES ('upgradetoken','user','Retained history','talk')")
        conn.close()
        shared = tmp_path / "shared"
        old = shared / "Channels" / "upgradetoken"
        old.mkdir(parents=True)
        (old / "CHANNEL.md").write_text("Retained memory")
        (shared / "Users" / "upgradeuser" / "istota" / "config").mkdir(parents=True)

        first = _docker_run(istota_image, config_dir, db_dir,
                            ["-c", _istota("init", "--relocate-rooms")], shared_dir=shared)
        assert first.returncode == 0, first.stdout + first.stderr
        def state():
            read = _docker_run(istota_image, config_dir, db_dir,
                               ["-c", "python /seed/room_state.py"], mounts=[(SEED_DIR, "/seed")])
            assert read.returncode == 0, read.stdout + read.stderr
            return json.loads(read.stdout)

        observed = state()
        token = observed["token"]
        assert token.startswith("rm_") and token != "upgradetoken", first.stdout
        assert observed["binding"] == [token, "upgradetoken"]
        assert observed["message"] == [token, "Retained history"]
        assert observed["tasks"] == upgrade._SEED_TASKS
        assert observed["mapping"] == token
        assert (shared / "Channels" / token / "CHANNEL.md").read_text() == "Retained memory"
        assert not old.exists()
        second = _docker_run(istota_image, config_dir, db_dir,
                             ["-c", _istota("init", "--relocate-rooms")], shared_dir=shared)
        assert second.returncode == 0, second.stdout + second.stderr
        assert state() == observed


class TestRoomBindingUpgrade:
    @pytest.mark.parametrize('ambiguous', [False, True])
    def test_binding_reference_upgrade_guards_singleton(
        self, volume_upgrade, istota_image, tmp_path, ambiguous,
    ):
        """The shipped init upgrades old bindings, or refuses before mutation."""
        db_dir = tmp_path / 'db'
        path = upgrade.build_anchor_db(REPO, volume_upgrade.anchor.commit, db_dir / 'istota.db')
        with sqlite3.connect(path) as conn:
            constrained = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='idx_room_bindings_unique_ref'"
            ).fetchone()
        conn.close()
        require_the_anchor_predates(
            volume_upgrade.anchor, bool(constrained), "the room-binding singleton constraint"
        )
        with sqlite3.connect(path) as conn:
            for token in ('binding-one', 'binding-two'):
                conn.execute(
                    "INSERT INTO rooms(token,user_id,origin,name) VALUES (?, 'upgradeuser', 'talk', 'Retained room')",
                    (token,),
                )
                ref = 'same-ref' if ambiguous else token
                conn.execute(
                    "INSERT INTO room_bindings(room_token,surface,surface_ref) VALUES (?, 'talk', ?)",
                    (token, ref),
                )
            conn.commit()
        conn.close()
        def state():
            read = _docker_run(
                istota_image, volume_upgrade.config_dir, db_dir,
                ['-c', 'python /seed/binding_state.py'], mounts=[(SEED_DIR, '/seed')],
            )
            assert read.returncode == 0, read.stdout + read.stderr
            return json.loads(read.stdout)

        before = state()
        result = _docker_run(
            istota_image, volume_upgrade.config_dir, db_dir, ['-c', _istota('init')],
        )
        after = state()
        if ambiguous:
            assert result.returncode != 0, result.stdout + result.stderr
            assert 'ambiguous room bindings' in result.stdout + result.stderr
            assert after == before
        else:
            assert result.returncode == 0, result.stdout + result.stderr
            assert after['unique'], 'upgraded artifact has no unique binding reference index'
            assert after['count'] == 2
            assert after['refused'], 'upgraded artifact accepted a duplicate binding reference'


#: The shipped run contract, as `docker run` flags. The compose file is the
#: authority (tests/test_container_security_profiles.py holds the lean file to
#: it); this is the same set for a single container, since the case below boots
#: the image's own ENTRYPOINT, root phase included, which needs the grant.
_RUN_CONTRACT = [
    "--security-opt", f"seccomp={REPO / 'docker' / 'istota' / 'seccomp-istota.json'}",
    "--security-opt", "apparmor=istota",
    "--security-opt", "systempaths=unconfined",
    "--security-opt", "no-new-privileges:true",
    "--cap-drop", "ALL",
    "--cap-add", "CHOWN", "--cap-add", "FOWNER", "--cap-add", "SETUID",
    "--cap-add", "SETGID", "--cap-add", "SETPCAP", "--cap-add", "SYS_ADMIN",
    "--read-only", "--tmpfs", "/tmp", "--tmpfs", "/mnt/shared",
    "--cgroupns", "private",
]

ENTRYPOINT_BOOT_TIMEOUT = 300


@dataclass(frozen=True)
class EntrypointBoot:
    """The new image's own entrypoint, run over a rendered config's volume."""

    anchor: Anchor
    before_sha: str
    after_sha: str
    # Why the digest could not be read, if it could not: not a rewrite.
    after_error: str
    config_owner: str
    marker_present: bool
    pid1: str
    logs: str
    # The admin, and the Git accounts after the first start and after a second.
    admin: str
    accounts: list[list]
    accounts_after_restart: list[list]
    daemon_starts: int


#: A line of the daemon's that comes after it has copied the accounts. The doctor's
#: is not one: it runs on a thread that starts before the copy.
_PAST_THE_IMPORT = "STARTUP Started persistent asyncio runtime"

_READ_FORGE_ACCOUNTS = """
import json, sqlite3
conn = sqlite3.connect("file:/data/db/istota.db?mode=ro", uri=True)
print(json.dumps(conn.execute(
    "SELECT owner_kind, owner_id, name, updated_by, updated_at, sealed FROM forge_accounts"
    " ORDER BY owner_kind, owner_id, name").fetchall()))
"""


def _forge_accounts_after_start(container: str, starts: int) -> tuple[list[list], int]:
    """The account rows once the daemon has started ``starts`` times, and how often it has."""
    deadline = time.monotonic() + ENTRYPOINT_BOOT_TIMEOUT
    seen = 0
    while time.monotonic() < deadline:
        logs = _docker("logs", container)
        seen = (logs.stdout + logs.stderr).count(_PAST_THE_IMPORT)
        if seen >= starts:
            break
        time.sleep(2)
    read = _docker("exec", container, "istota-drop", "python3", "-c", _READ_FORGE_ACCOUNTS)
    return (json.loads(read.stdout) if read.returncode == 0 else []), seen


def _docker(*argv: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=timeout)


@pytest.fixture(scope="session")
def entrypoint_boot(istota_image, platform, tmp_path_factory) -> EntrypointBoot:
    """A pre-change Docker install's volume, booted by the new image as shipped.

    What an existing Docker deployment has on its state volume: a `config.toml`
    the old entrypoint rendered, owned by root because the old daemon ran as
    root, and that release's database. The new entrypoint must treat the file as
    the operator's own (read it, never rewrite it), fix the ownership once, and
    start the daemon. Every other case in this file runs the image with its
    entrypoint overridden; this one runs the root phase and `entrypoint.sh`.

    From a `--from` release whose config `istota setup` wrote, the volume is
    still seeded root-owned, a state that release never left; the properties
    asserted (read, never rewritten, handed over once) hold either way.
    """
    shape = "volume"
    anchor = anchor_for(shape)
    if anchor.commit == upgrade.resolve_anchor(REPO, ref="HEAD").commit:
        pytest.skip(f"the {shape} anchor is HEAD itself; nothing was rendered by an older release")
    env = upgrade.render_env(nextcloud_url="placeholder")
    captured = upgrade.capture_config(
        repo=REPO, anchor=anchor, image=istota_image.tag, env=env,
        platform=platform, refresh=bool(os.environ.get("ISTOTA_UPGRADE_REFRESH")),
    )
    staging = tmp_path_factory.mktemp("upgrade-entrypoint")
    shutil.copy2(captured, staging / "config.toml")
    (staging / "admins").write_text(f"{env['USER_NAME']}\n")
    upgrade.build_anchor_db(REPO, anchor.commit, staging / "istota.db")
    before_sha = hashlib.sha256((staging / "config.toml").read_bytes()).hexdigest()

    suffix = uuid.uuid4().hex[:8]
    volume = f"istota-upgrade-entrypoint-{suffix}"
    container = f"istota-upgrade-entrypoint-{suffix}"
    platform_args = ["--platform", istota_image.platform] if istota_image.platform else []
    try:
        seeded = _docker(
            "run", "--rm", *platform_args, "--entrypoint", "/bin/sh",
            "-v", f"{volume}:/data", "-v", f"{staging}:/src:ro", istota_image.tag, "-c",
            "mkdir -p /data/config /data/db && cp /src/config.toml /src/admins /data/config/"
            " && cp /src/istota.db /data/db/ && rm -f /data/.ownership-10001"
            " && chown -R 0:0 /data",
        )
        assert seeded.returncode == 0, seeded.stderr
        started = _docker(
            "run", "-d", *platform_args, "--name", container, *_RUN_CONTRACT,
            # The rendered config names a Nextcloud and workspace /mnt/shared,
            # which the entrypoint refuses unless it is the rclone mount. The
            # run contract's tmpfs there plus the full tier's concession lets
            # the boot reach the daemon with the file as the old release
            # rendered it.
            "-e", "ISTOTA_TESTBED_SHARED_VOLUME_WORKSPACE=1",
            "-v", f"{volume}:/data", istota_image.tag,
        )
        assert started.returncode == 0, started.stderr

        deadline = time.monotonic() + ENTRYPOINT_BOOT_TIMEOUT
        pid1 = ""
        while time.monotonic() < deadline:
            state = _docker("inspect", "-f", "{{.State.Running}}", container)
            if state.stdout.strip() != "true":
                break
            probe = _docker("exec", container, "sh", "-c", "tr '\\0' ' ' </proc/1/cmdline")
            pid1 = probe.stdout.strip()
            if "istota-scheduler" in pid1:
                break
            time.sleep(2)
        # As the daemon's uid: a setup-written config is 0600, and the run
        # contract's uid 0 has no CAP_DAC_OVERRIDE to read it once it is 10001's.
        after = _docker("exec", container, "istota-drop", "sha256sum", "/data/config/config.toml")
        owner = _docker("exec", container, "stat", "-c", "%u", "/data/config/config.toml")
        marker = _docker("exec", container, "test", "-e", "/data/.ownership-10001")
        accounts, _ = _forge_accounts_after_start(container, 1)
        _docker("restart", container)
        accounts_after_restart, daemon_starts = _forge_accounts_after_start(container, 2)
        logs = _docker("logs", container)
        return EntrypointBoot(
            anchor=anchor,
            before_sha=before_sha,
            after_sha=(after.stdout.split() or [""])[0],
            after_error="" if after.returncode == 0 else after.stderr.strip(),
            config_owner=owner.stdout.strip(),
            marker_present=marker.returncode == 0,
            pid1=pid1,
            logs=upgrade._scrub(logs.stdout + logs.stderr, env),
            admin=env["USER_NAME"],
            accounts=accounts,
            accounts_after_restart=accounts_after_restart,
            daemon_starts=daemon_starts,
        )
    finally:
        _docker("rm", "-f", container)
        _docker("volume", "rm", "-f", volume)


class TestTheOperatorsGitAccountIsCopiedOnce:
    """The old config's `[developer]` token becomes the admin's own account (spec: forge-accounts)."""

    def test_the_admin_has_it_after_the_first_start(self, entrypoint_boot):
        assert [row[:4] for row in entrypoint_boot.accounts] == [
            ["user", entrypoint_boot.admin, "gitlab", "import"]
        ], entrypoint_boot.logs[-4000:]

    def test_a_second_start_changes_nothing(self, entrypoint_boot):
        assert entrypoint_boot.daemon_starts == 2, entrypoint_boot.logs[-4000:]
        assert entrypoint_boot.accounts
        assert entrypoint_boot.accounts_after_restart == entrypoint_boot.accounts


class TestTheNewEntrypointKeepsARenderedConfig:
    """The upgrade-tier case for the one-deployment-shape spec's Stage 3.

    The old entrypoint rendered `config.toml` from the environment on every
    boot. The new one never writes it, so the file an existing install already
    has becomes the operator's, unchanged, and the boot goes on from it.
    """

    def test_the_daemon_starts_from_it(self, entrypoint_boot):
        assert "istota-scheduler" in entrypoint_boot.pid1, (
            f"pid 1 is {entrypoint_boot.pid1!r}, not the scheduler, over "
            f"{entrypoint_boot.anchor.ref}'s rendered config\n{entrypoint_boot.logs[-4000:]}"
        )

    def test_the_file_is_not_rewritten(self, entrypoint_boot):
        assert not entrypoint_boot.after_error, (
            f"could not read config.toml as the daemon's uid after the boot: "
            f"{entrypoint_boot.after_error}\n" + entrypoint_boot.logs[-4000:]
        )
        assert entrypoint_boot.after_sha == entrypoint_boot.before_sha, (
            "the new entrypoint changed a config.toml it should treat as input\n"
            + entrypoint_boot.logs[-4000:]
        )

    def test_the_root_owned_volume_is_handed_to_the_daemon_once(self, entrypoint_boot):
        assert entrypoint_boot.config_owner == "10001", entrypoint_boot.logs[-4000:]
        assert entrypoint_boot.marker_present

    def test_nothing_was_refused(self, entrypoint_boot):
        assert "REFUSE" not in entrypoint_boot.logs, entrypoint_boot.logs[-4000:]


# --- Rollback across a newer schema -------------------------------------------
#
# `istota-stack rollback` starts an older image over a volume a newer one has
# migrated. Every release from the one-deployment-shape spec's Stage 6 on stamps
# its schema level (`PRAGMA user_version`) and refuses a higher one; the floor
# release predates the stamp and cannot refuse, so "older image" here is the
# session's own image over a database stamped one level above it, which is
# exactly the state the next schema bump will leave behind.

ROLLBACK_EXIT_TIMEOUT = 240


@dataclass(frozen=True)
class RollbackBoot:
    exit_code: int
    logs: str
    check_exit: int
    check_output: str
    stamped: int
    after: int


def _user_version_in(volume: str, image: BuiltImage, platform_args: list[str]) -> int:
    probe = _docker(
        "run", "--rm", *platform_args, "--entrypoint", "python3", "-v", f"{volume}:/data",
        image.tag, "-c",
        "import sqlite3; print(sqlite3.connect('file:/data/db/istota.db?mode=ro', uri=True)"
        ".execute('PRAGMA user_version').fetchone()[0])",
    )
    assert probe.returncode == 0, probe.stderr
    return int(probe.stdout.strip())


@pytest.fixture(scope="session")
def rollback_boot(istota_image) -> RollbackBoot:
    from istota.db import SCHEMA_VERSION

    newer = SCHEMA_VERSION + 1
    suffix = uuid.uuid4().hex[:8]
    volume = f"istota-upgrade-rollback-{suffix}"
    container = f"istota-upgrade-rollback-{suffix}"
    platform_args = ["--platform", istota_image.platform] if istota_image.platform else []
    try:
        seeded = _docker(
            "run", "--rm", *platform_args, "--entrypoint", "istota-drop",
            "-e", "ISTOTA_PROVIDER_ANTHROPIC_API_KEY=rollback-unused-key",
            "-v", f"{volume}:/data", istota_image.tag, "sh", "-c",
            "istota setup --yes --user alice --brain native --native-provider anthropic"
            " --native-model scripted-test-model"
            " >/dev/null && istota -c /data/config/config.toml init >/dev/null"
            f" && python3 -c \"import sqlite3; c=sqlite3.connect('/data/db/istota.db');"
            f" c.execute('PRAGMA user_version = {newer}'); c.commit()\"",
            timeout=300,
        )
        assert seeded.returncode == 0, seeded.stdout + seeded.stderr
        stamped = _user_version_in(volume, istota_image, platform_args)

        check = _docker(
            "run", "--rm", *platform_args, "--entrypoint", "istota-drop",
            "-v", f"{volume}:/data", istota_image.tag,
            "istota", "-c", "/data/config/config.toml", "init", "--check-schema",
        )

        started = _docker(
            "run", "-d", *platform_args, "--name", container, *_RUN_CONTRACT,
            "-v", f"{volume}:/data", istota_image.tag,
        )
        assert started.returncode == 0, started.stderr
        # Polled rather than `docker wait`: an image that does not refuse starts
        # the daemon and never exits, and that has to read as a failed
        # assertion, not a fixture error.
        exit_code = -1
        deadline = time.monotonic() + ROLLBACK_EXIT_TIMEOUT
        while time.monotonic() < deadline:
            state = _docker("inspect", "-f", "{{.State.Running}} {{.State.ExitCode}}", container)
            running, _, code = state.stdout.strip().partition(" ")
            if running == "false":
                exit_code = int(code or -1)
                break
            logs = _docker("logs", container)
            if "Starting scheduler daemon" in logs.stdout + logs.stderr:
                break
            time.sleep(2)
        logs = _docker("logs", container)
        return RollbackBoot(
            exit_code=exit_code,
            logs=logs.stdout + logs.stderr,
            check_exit=check.returncode,
            check_output=check.stdout + check.stderr,
            stamped=stamped,
            after=_user_version_in(volume, istota_image, platform_args),
        )
    finally:
        _docker("rm", "-f", container)
        _docker("volume", "rm", "-f", volume)


class TestAnOlderImageRefusesANewerSchema:
    """The upgrade-tier rollback case: refuse cleanly, change nothing."""

    def test_the_boot_exits_with_the_schema_refusal(self, rollback_boot):
        assert rollback_boot.exit_code == 3, (
            f"exit {rollback_boot.exit_code}\n{rollback_boot.logs[-4000:]}"
        )
        assert "REFUSE" in rollback_boot.logs and "schema" in rollback_boot.logs

    def test_the_daemon_never_started(self, rollback_boot):
        assert "Starting scheduler daemon" not in rollback_boot.logs

    def test_the_database_keeps_the_newer_stamp(self, rollback_boot):
        assert rollback_boot.after == rollback_boot.stamped

    def test_the_rollback_preflight_says_so_without_writing(self, rollback_boot):
        assert rollback_boot.check_exit == 3, rollback_boot.check_output


class TestEgressSeedUpgrade:
    def test_an_existing_job_comes_in_open_once_and_a_later_one_does_not(
        self, volume_upgrade, istota_image, tmp_path,
    ):
        config_dir = tmp_path / "config"
        shutil.copytree(volume_upgrade.config_dir, config_dir)
        config_file = config_dir / "config.toml"
        config = tomllib.loads(config_file.read_text())
        config["workspace_path"] = "/data/db/workspace"
        config.pop("nextcloud_mount_path", None)
        config.pop("workspace_mount_path", None)
        config["nextcloud"]["url"] = ""
        config_file.write_text(toml_write.dumps(config))
        db_dir = tmp_path / "db"
        path = upgrade.build_anchor_db(REPO, volume_upgrade.anchor.commit, db_dir / "istota.db")
        with sqlite3.connect(path) as conn:
            granted = conn.execute("SELECT 1 FROM sqlite_master WHERE name='egress_grants'").fetchone()
        conn.close()
        require_the_anchor_predates(volume_upgrade.anchor, bool(granted), "the egress_grants table")
        with sqlite3.connect(path) as conn:
            conn.execute("INSERT INTO scheduled_jobs(user_id,name,cron_expression,prompt) "
                         "VALUES ('upgradeuser','digest','0 6 * * *','read the news')")
        conn.close()

        def init():
            migrated = _docker_run(istota_image, config_dir, db_dir, ["-c", _istota("init")])
            assert migrated.returncode == 0, migrated.stdout + migrated.stderr

        init()
        with sqlite3.connect(path) as conn:
            conn.row_factory = sqlite3.Row
            job = conn.execute("SELECT * FROM scheduled_jobs WHERE name='digest'").fetchone()
            assert job["reach"] == "private"
            task_columns = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
            assert "egress_posture" in task_columns
            grants = conn.execute("SELECT subject, entry, decided_via FROM egress_grants").fetchall()
            assert [tuple(g) for g in grants] == [
                ("cron:digest", f"open:{job_digest(job)}", "migration")]
            conn.execute("INSERT INTO scheduled_jobs(user_id,name,cron_expression,prompt) "
                         "VALUES ('upgradeuser','later','0 6 * * *','planted')")
        conn.close()

        init()
        with sqlite3.connect(path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM egress_grants").fetchone()[0] == 1
        conn.close()


class TestGroupBriefingsUpgrade:
    def test_old_defaults_and_publisher_survive_upgrade_and_partial_delivery_restart(
        self, volume_upgrade, istota_image, tmp_path,
    ):
        config_dir = tmp_path / "config"
        shutil.copytree(volume_upgrade.config_dir, config_dir)
        config_file = config_dir / "config.toml"
        config = tomllib.loads(config_file.read_text())
        config["workspace_path"] = "/data/db/workspace"
        config.pop("nextcloud_mount_path", None)
        config.pop("workspace_mount_path", None)
        config["nextcloud"]["url"] = ""
        config["email"].update(enabled=True, bot_email="bot@example.com")
        config.setdefault("briefings", {})["shared_blocks"] = []
        config["default_briefings"] = [{"name": "daily", "cron": "0 7 * * *", "output": "email",
            "blocks": [{"title": "News", "render_mode": "structured", "sources": [
                {"kind": "shared_block", "config": {"name": "retained"}}]}]}]
        config_file.write_text(toml_write.dumps(config))
        db_dir = tmp_path / "db"
        path = upgrade.build_anchor_db(REPO, volume_upgrade.anchor.commit, db_dir / "istota.db")
        with sqlite3.connect(path) as conn:
            grouped = conn.execute("SELECT 1 FROM sqlite_master WHERE name='group_briefing_configs'").fetchone()
        conn.close()
        require_the_anchor_predates(volume_upgrade.anchor, bool(grouped), "the group_briefing_configs table")
        with sqlite3.connect(path) as conn:
            assert "system_key" not in {row[1] for row in conn.execute("PRAGMA table_info(groups)")}
            assert "excluded_user_ids_json" not in {row[1] for row in conn.execute("PRAGMA table_info(group_briefing_configs)")}
            for user in ("upgradeuser", "bob", "carol", "dave"):
                conn.execute("INSERT INTO user_profiles(user_id,email_addresses,default_briefings) VALUES (?,?,?)",
                             (user, json.dumps([user + "@example.com"]), int(user != "bob")))
            conn.execute("INSERT INTO briefing_configs(user_id,name,cron_expression,conversation_token,components,output) VALUES ('upgradeuser','daily','0 9 * * *','','{}','email')")
            conn.execute("INSERT INTO scheduled_jobs(user_id,name,cron_expression,prompt,publish_shared_kv) "
                         "VALUES ('upgradeuser','publisher','0 6 * * *','Public news','news')")
            conn.execute("INSERT INTO shared_kv(namespace,key,value,written_by,updated_at) "
                         "VALUES ('briefing_shared_blocks','retained',?,'upgradeuser','2026-01-01 00:00:00')",
                         (json.dumps({"text": "Retained public story", "trusted": True}),))
        conn.close()
        for phase in ("prepare", "resume"):
            migrated = _docker_run(istota_image, config_dir, db_dir, ["-c", _istota("init")])
            assert migrated.returncode == 0, migrated.stdout + migrated.stderr
            witnessed = _docker_run(istota_image, config_dir, db_dir,
                ["-c", "ISTOTA_ADMINS_FILE=/data/config/admins python /seed/group_briefing_state.py " + phase], mounts=[(SEED_DIR, "/seed")])
            assert witnessed.returncode == 0, witnessed.stdout + witnessed.stderr
            observed = json.loads(witnessed.stdout)
            if phase == "prepare":
                assert observed == {"partial": {"upgradeuser": "sent", "bob": "skipped", "carol": "failed", "dave": "uncertain"},
                                    "default_exclusions": []}
            else:
                assert observed == {"retried": ["carol@example.com"], "acknowledged": ["dave@example.com"],
                                    "same_edition": True, "retirement_survived_restart": True, "rollback": True}


# The last release before `_migrate_group_owned_rooms`. SCHEMA_VERSION was left
# at 1 by that migration; the provider columns (model-catalogue D22) raised it
# to 2, so a rollback to this release is now refused by the stamp. The floor
# predates `rooms.group_id`, so it cannot hold a linked room.
GROUP_ROOMS_RELEASE = "v0.46.0"


@pytest.fixture(scope="session")
def group_room_upgrade(volume_upgrade, istota_image, tmp_path_factory) -> dict:
    """The witness over `schema.sql` alone, a fresh database, the floor's and the release's.

    `schema.sql` alone is the oracle, not the fresh database: `_run_migrations`
    creates `rooms` before `schema.sql` runs, even on an empty file, so a fresh
    database carries the migration's column definition too and would agree
    with a drifted one.
    """
    root = tmp_path_factory.mktemp("upgrade-group-rooms")
    declared = root / "declared"
    declared.mkdir()
    with sqlite3.connect(declared / "istota.db") as conn:
        conn.executescript((REPO / "schema.sql").read_text())
    conn.close()

    def state(db_dir: Path) -> dict:
        read = _docker_run(istota_image, volume_upgrade.config_dir, db_dir,
                           ["-c", "python /seed/group_room_state.py"], mounts=[(SEED_DIR, "/seed")])
        assert read.returncode == 0, read.stdout + read.stderr
        return json.loads(read.stdout)

    fresh = root / "fresh"
    fresh.mkdir()
    made = _docker_run(istota_image, volume_upgrade.config_dir, fresh, ["-c", _istota("init")])
    assert made.returncode == 0, made.stdout + made.stderr

    release = root / "release"
    anchor = upgrade.resolve_anchor(REPO, ref=GROUP_ROOMS_RELEASE)
    path = upgrade.build_anchor_db(REPO, anchor.commit, release / "istota.db")
    with sqlite3.connect(path) as conn:
        old_columns = {row[1] for table in ("rooms", "room_policy")
                       for row in conn.execute(f"PRAGMA table_info({table})")}
        assert "veto_on_by" in old_columns, old_columns
        assert not {"membership_source", "run_by_group", "run_offered_by", "audience_told"} & old_columns
        conn.execute("INSERT INTO groups(group_id,display_name,created_by) "
                     "VALUES ('upgrade-group','Upgrade group','upgradeuser')")
        conn.execute("INSERT INTO rooms(token,user_id,origin,name,group_id) "
                     "VALUES ('rm_upgradelinked','upgradeuser','web','Group upgrade linked','upgrade-group')")
        conn.execute("INSERT INTO rooms(token,user_id,origin,name) "
                     "VALUES ('rm_upgradeplain','upgradeuser','web','Group upgrade plain')")
    conn.close()
    migrated = _docker_run(istota_image, volume_upgrade.config_dir, release, ["-c", _istota("init")])
    assert migrated.returncode == 0, migrated.stdout + migrated.stderr
    first = state(release)
    again = _docker_run(istota_image, volume_upgrade.config_dir, release, ["-c", _istota("init")])
    assert again.returncode == 0, again.stdout + again.stderr

    return {"declared": state(declared), "fresh": state(fresh),
            "floor": state(volume_upgrade.db_dir), "release": first, "release_again": state(release)}


class TestGroupOwnedRoomsUpgrade:
    """The group-owned-rooms and group-run-rooms migrations over a retained database.

    Controls, for the first of the two: `scripts/test-image-negative-control.sh
    group-rooms`. The default suite holds the second (`test_group_run_rooms.py`).
    """

    def test_an_upgraded_database_matches_a_fresh_one(self, group_room_upgrade):
        declared = group_room_upgrade["declared"]["schema"]
        assert set(declared["columns"]) == {
            "rooms.membership_source", "rooms.run_by_group", "rooms.run_offered_by",
            "room_policy.audience_told",
        }, declared
        assert declared["requests"] and declared["index"][1], declared
        for name in ("fresh", "floor", "release"):
            assert group_room_upgrade[name]["schema"] == declared, (
                f"the {name} database's group-room schema is not the one schema.sql declares"
            )

    def test_the_migration_is_markered_and_a_second_init_changes_nothing(self, group_room_upgrade):
        assert not group_room_upgrade["declared"]["markers"]
        for name in ("fresh", "floor", "release"):
            assert group_room_upgrade[name]["markers"] == ["group_owned_rooms_v1", "group_run_rooms_v1"], (
                f"the {name} database lacks a marker"
            )
        assert group_room_upgrade["release_again"] == group_room_upgrade["release"], (
            "a second init changed the migrated state"
        )

    def test_no_linked_room_is_converted(self, group_room_upgrade):
        assert group_room_upgrade["release"]["rooms"] == {
            "Group upgrade linked": ["upgrade-group", "room", None, None],
            "Group upgrade plain": [None, "room", None, None],
        }


@dataclass(frozen=True)
class MemoryRooms:
    """`seed/memory_rooms.py state` at each step, and what the product found."""

    anchor: Anchor
    old: dict
    migrated: dict
    maintained: dict
    replayed: dict
    found: dict
    log: str


@pytest.fixture(scope="session")
def memory_rooms(volume_upgrade, istota_image, tmp_path_factory) -> MemoryRooms:
    """An old release's index, through `init` and the daily maintenance pass.

    The old release wrote a finished turn under its user and again under its
    room. Its rows are made here and its vectors by the new image's sqlite-vec,
    since the old image is not built.
    """
    root = tmp_path_factory.mktemp("upgrade-memory-rooms")
    config_dir = root / "config"
    shutil.copytree(volume_upgrade.config_dir, config_dir)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text())
    config["workspace_path"] = "/data/db/workspace"
    config.pop("nextcloud_mount_path", None)
    config.pop("workspace_mount_path", None)
    config["nextcloud"]["url"] = ""
    config_file.write_text(toml_write.dumps(config))

    db_dir = root / "db"
    path = upgrade.build_anchor_db(REPO, volume_upgrade.anchor.commit, db_dir / "istota.db")
    (db_dir / "workspace").mkdir()
    with_vector = []
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(memory_chunks)")}
        now = conn.execute("SELECT datetime('now', '-1 day')").fetchone()[0]
        hours_later = conn.execute("SELECT datetime('now', '-20 hours')").fetchone()[0]

        def add(namespace, source_id, text, *, chunk=0, vector=True, written=now):
            row_id = conn.execute(
                "INSERT INTO memory_chunks(user_id,source_type,source_id,chunk_index,content,"
                "content_hash,metadata_json,created_at) VALUES (?,'conversation',?,?,?,?,?,?)",
                (namespace, source_id, chunk, text, hashlib.sha256(text.encode()).hexdigest(),
                 json.dumps({"task_id": source_id}), written),
            ).lastrowid
            if vector:
                with_vector.append(str(row_id))

        for namespace in ("upgradeuser", "channel:one"):
            add(namespace, "101", "the cottonwood permit is filed")
            add(namespace, "101", "and its second half", chunk=1)
        add("upgradeuser", "102", "the heronstone delivery is late", vector=False)
        add("channel:two", "102", "the heronstone delivery is late")
        for namespace in ("bob", "channel:one"):
            add(namespace, "103", "the quokkafern code changed", vector=False)
        add("upgradeuser", "104", "a turn in no room")
        add("channel:one", "105", "a turn of nobody here")
        add("upgradeuser", "106", "indexed again later", written=hours_later)
        add("channel:one", "106", "indexed again later")
        add("upgradeuser", "107", "Done.")
        add("channel:one", "108", "Done.")
    conn.close()
    require_the_anchor_predates(
        volume_upgrade.anchor, "room_namespace" in columns, "memory_chunks.room_namespace")

    logs = []

    def run(script):
        done = _docker_run(istota_image, config_dir, db_dir, ["-c", script], mounts=[(SEED_DIR, "/seed")])
        assert done.returncode == 0, done.stdout + done.stderr
        logs.append(done.stderr)
        return done.stdout

    def witness(command):
        return run(f"python /seed/memory_rooms.py {command}")

    def state():
        return json.loads(witness("state /data/db/istota.db"))

    def init_and_maintain():
        run(_istota("init"))
        migrated = state()
        run(f"ISTOTA_CONFIG_PATH={upgrade.CONTAINER_CONFIG} python /seed/memory_rooms.py maintain")
        return migrated, state()

    witness(f"vectors /data/db/istota.db {' '.join(with_vector)}")
    old = state()
    migrated, maintained = init_and_maintain()
    found = json.loads(witness(
        "search /data/db/istota.db cottonwood upgradeuser bob channel:one channel:two"))
    _, replayed = init_and_maintain()
    return MemoryRooms(volume_upgrade.anchor, old, migrated, maintained, replayed, found, "\n".join(logs))


class TestMemoryRoomRows:
    """A room turn an old release indexed twice becomes one row that both read."""

    def test_the_old_index_had_a_row_for_each_reader(self, memory_rooms):
        """Otherwise the rest has nothing to observe."""
        assert len(memory_rooms.old["rows"]) == 14
        assert not any(room for _user, room, _source in memory_rooms.old["rows"])
        assert len(memory_rooms.old["vectors"]) == 11

    def test_init_changes_nothing_that_is_stored(self, memory_rooms):
        assert memory_rooms.migrated == memory_rooms.old

    def test_a_turn_of_a_user_in_a_room_is_one_row(self, memory_rooms):
        assert sorted(memory_rooms.maintained["rows"], key=str) == sorted([
            ["upgradeuser", "channel:one", "101"], ["upgradeuser", "channel:one", "101"],
            ["upgradeuser", "channel:two", "102"], ["bob", "channel:one", "103"],
            ["upgradeuser", None, "104"], ["channel:one", None, "105"],
            # Written hours apart, so each keeps the date its reader loses it on.
            ["upgradeuser", None, "106"], ["channel:one", None, "106"],
            # One text of two turns.
            ["upgradeuser", None, "107"], ["channel:one", None, "108"],
        ], key=str), memory_rooms.log

    def test_every_namespace_reads_what_it_read(self, memory_rooms):
        """Text, source, date, text index and vector alike."""
        expected = json.loads(json.dumps(memory_rooms.old["reads"]))
        assert set(expected) == {"upgradeuser", "bob", "channel:one", "channel:two"}
        # Only the room's row had this vector, and the row that stays is the user's.
        assert expected["upgradeuser"]["102#0"]["vector"] is None
        expected["upgradeuser"]["102#0"]["vector"] = "right"
        assert memory_rooms.maintained["reads"] == expected, memory_rooms.log

    def test_no_vector_is_left_without_a_row(self, memory_rooms):
        assert set(memory_rooms.maintained["vectors"]) <= set(memory_rooms.maintained["ids"])
        assert len(memory_rooms.maintained["vectors"]) == 9

    def test_the_products_own_search_finds_it_from_both_sides(self, memory_rooms):
        assert memory_rooms.found == {
            "upgradeuser": ["101"], "channel:one": ["101"], "bob": [], "channel:two": []}

    def test_another_update_and_another_day_change_nothing(self, memory_rooms):
        assert memory_rooms.replayed == memory_rooms.maintained
