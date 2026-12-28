"""The guard that refuses a release cut with no announcement in front of it.

`scripts/release.sh` requires the `[Unreleased]` section to open with prose —
everything before the first `### ` heading — because that is what both
extractors emit ahead of the changeset, in the tag annotation and in the
GitHub Release body. See `.claude/rules/releases.md`.

The guard is a python heredoc inside the shell script, and it is extracted
from the shipped file rather than restated here: a copy of it in this module
would be the thing that drifts, and the guard's whole job is to be running on
the day somebody forgets. `scripts/release.sh` itself is not run — it pushes
tags — so what is exercised is the check, against a CHANGELOG in a tmp dir.
"""

import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
RELEASE_SH = REPO / "scripts" / "release.sh"

CANONICAL_SECTIONS = "### Added\n\n- Something a person can see.\n"


def _guard_source() -> str:
    text = RELEASE_SH.read_text()
    m = re.search(r"<<'ANNOUNCEMENT_CHECK'\n(.*?)\nANNOUNCEMENT_CHECK\n", text, re.S)
    assert m, "the announcement guard is no longer a heredoc in scripts/release.sh"
    return m.group(1)


def _run(tmp_path: Path, changelog: str) -> subprocess.CompletedProcess:
    (tmp_path / "CHANGELOG.md").write_text(changelog)
    return subprocess.run(
        [sys.executable, "-c", _guard_source()],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )


def _changelog(unreleased_body: str) -> str:
    return (
        "# Changelog\n\n"
        "## [Unreleased]\n\n"
        f"{unreleased_body}"
        "## [0.40.1] - 2026-08-12\n\n"
        "### Fixed\n\n- An older release, which the guard must not read.\n"
    )


ANNOUNCEMENT = (
    "This release is mostly one thing: the boundary the deployment reported as "
    "working was not working, on the shape that ships. It also carries the "
    "offline web chat work, and a bell that collects everything waiting on you.\n\n"
    "**Before you upgrade.** Reissue your forge tokens; the CLIs need wider scopes "
    "than the wrappers they replace.\n\n"
)


class TestTheGuardAcceptsAnAnnouncement:
    def test_prose_before_the_first_subsection_passes(self, tmp_path):
        r = _run(tmp_path, _changelog(ANNOUNCEMENT + CANONICAL_SECTIONS))
        assert r.returncode == 0, r.stderr


class TestTheGuardRefuses:
    def test_a_section_that_goes_straight_into_the_changeset(self, tmp_path):
        r = _run(tmp_path, _changelog(CANONICAL_SECTIONS))
        assert r.returncode != 0
        assert "no release announcement" in r.stderr

    def test_a_placeholder_too_short_to_be_an_announcement(self, tmp_path):
        r = _run(tmp_path, _changelog("Bug fixes.\n\n" + CANONICAL_SECTIONS))
        assert r.returncode != 0
        assert "no release announcement" in r.stderr

    def test_a_third_level_heading_inside_the_announcement(self, tmp_path):
        # Reordered to the bottom of the release notes by both extractors,
        # which is the announcement arriving after what it introduces.
        body = ANNOUNCEMENT + "### Highlights\n\nMore prose.\n\n" + CANONICAL_SECTIONS
        r = _run(tmp_path, _changelog(body))
        assert r.returncode != 0
        assert "Highlights" in r.stderr

    def test_a_top_level_heading_inside_the_announcement(self, tmp_path):
        body = ANNOUNCEMENT + "## Security\n\nMore prose.\n\n" + CANONICAL_SECTIONS
        r = _run(tmp_path, _changelog(body))
        assert r.returncode != 0
        assert "## Security" in r.stderr

    def test_a_misspelled_changeset_subsection(self, tmp_path):
        # Same mechanism as a stray heading: not a canonical bucket, so it is
        # emitted after `### Security` rather than where it was written.
        body = ANNOUNCEMENT + "### Fixes\n\n- Something.\n\n" + CANONICAL_SECTIONS
        r = _run(tmp_path, _changelog(body))
        assert r.returncode != 0
        assert "Fixes" in r.stderr


class TestTheGuardReadsTheRightSection:
    def test_an_announcement_on_the_previous_release_does_not_count(self, tmp_path):
        changelog = (
            "# Changelog\n\n"
            "## [Unreleased]\n\n"
            f"{CANONICAL_SECTIONS}\n"
            "## [0.40.1] - 2026-08-12\n\n"
            f"{ANNOUNCEMENT}"
            "### Fixed\n\n- Something.\n"
        )
        r = _run(tmp_path, changelog)
        assert r.returncode != 0
        assert "no release announcement" in r.stderr


class TestTheEscapeHatch:
    def test_the_script_takes_no_announcement_and_a_version_in_either_order(self):
        text = RELEASE_SH.read_text()
        assert "--no-announcement" in text
        assert 'REQUIRE_ANNOUNCEMENT=0' in text

    @pytest.mark.parametrize(
        "argv",
        [
            ["0.9.0"],
            ["--no-announcement", "0.9.0"],
            ["0.9.0", "--codename", "Dumbo octopus"],
            ["--codename", "Dumbo octopus", "--no-announcement", "0.9.0"],
        ],
    )
    def test_the_argument_loop_finds_the_version(self, tmp_path, argv):
        r = _run_argument_loop(argv, '\necho "$NEW|$REQUIRE_ANNOUNCEMENT|$CODENAME"')
        assert r.returncode == 0, r.stderr
        version, required, codename = r.stdout.strip().split("|")
        assert version == "0.9.0"
        assert required == ("0" if "--no-announcement" in argv else "1")
        assert codename == ("Dumbo octopus" if "--codename" in argv else "")


def _run_argument_loop(argv, tail):
    loop = re.search(
        r"REQUIRE_ANNOUNCEMENT=1\n(.*?)\n: \"\$\{NEW:\?[^\n]*\n(.*?)\nfi\n",
        RELEASE_SH.read_text(),
        re.S,
    )
    assert loop, "the argument loop in scripts/release.sh has moved"
    script = (
        "REQUIRE_ANNOUNCEMENT=1\n"
        + loop.group(1)
        + '\n: "${NEW:?}"\n'
        + loop.group(2)
        + "\nfi"
        + tail
    )
    return subprocess.run(
        ["bash", "-c", script, "release.sh", *argv],
        capture_output=True,
        text=True,
    )


class TestTheCodename:
    """A headline release's codename rides on its version heading.

    `scripts/release.sh` writes it there and `release.yml` reads it back for the
    GitHub Release title; both halves are extracted from the shipped files.
    """

    @pytest.mark.parametrize("name", ["Dumbo)", "a\nb", "", "x" * 61, "Octopus [x]"])
    def test_a_name_that_could_break_the_heading_is_refused(self, name):
        r = _run_argument_loop(["0.9.0", "--codename", name], "")
        if name == "":
            assert r.returncode == 0  # an empty name is no codename
        else:
            assert r.returncode != 0
            assert "codename must be" in r.stderr

    def _write_heading(self, tmp_path, codename):
        text = RELEASE_SH.read_text()
        m = re.search(r'"\$CODENAME" <<\'PY\'\n(.*?)\nPY\n', text, re.S)
        assert m, "the heading writer in scripts/release.sh has moved"
        (tmp_path / "CHANGELOG.md").write_text(
            "# Changelog\n\n## [Unreleased]\n\nNotes.\n\n"
            "[Unreleased]: https://example.invalid/compare/v0.8.0...main\n"
        )
        r = subprocess.run(
            [sys.executable, "-c", m.group(1), "0.9.0", "2026-10-13", "https://example.invalid", codename],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stderr

    def _title(self, tmp_path):
        import yaml

        workflow = yaml.safe_load((REPO / ".github" / "workflows" / "release.yml").read_text())
        step = next(
            s for s in workflow["jobs"]["release"]["steps"] if s.get("name") == "Create or update GitHub Release"
        )
        m = re.search(r"<<'PY'\n(.*?)\nPY\n", step["run"], re.S)
        assert m, "the title extractor in release.yml has moved"
        r = subprocess.run(
            [sys.executable, "-c", m.group(1)],
            cwd=tmp_path,
            env={"VERSION": "0.9.0", "TAG": "v0.9.0"},
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    def test_the_codename_reaches_the_release_title(self, tmp_path):
        self._write_heading(tmp_path, "Dumbo octopus")
        assert "## [0.9.0] - 2026-10-13 (Dumbo octopus)\n" in (tmp_path / "CHANGELOG.md").read_text()
        assert self._title(tmp_path) == "v0.9.0 (Dumbo octopus)"

    def test_a_release_without_one_is_titled_by_its_tag(self, tmp_path):
        self._write_heading(tmp_path, "")
        assert "## [0.9.0] - 2026-10-13\n" in (tmp_path / "CHANGELOG.md").read_text()
        assert self._title(tmp_path) == "v0.9.0"


class TestTheLengthLimits:
    """The section is release notes, not a merge log; 0.44.0 is the model."""

    def test_the_0_44_0_section_passes(self, tmp_path):
        text = (REPO / "CHANGELOG.md").read_text()
        m = re.search(r"^## \[0\.44\.0\][^\n]*\n(.*?)(?=^## \[)", text, re.M | re.S)
        assert m, "the 0.44.0 section is gone from CHANGELOG.md"
        r = _run(tmp_path, _changelog(m.group(1).lstrip("\n")))
        assert r.returncode == 0, r.stderr

    def test_a_long_changeset_entry_is_named(self, tmp_path):
        long_entry = "- **A feature** that " + "goes on " * 30 + "and on.\n"
        r = _run(tmp_path, _changelog(ANNOUNCEMENT + "### Added\n\n" + long_entry))
        assert r.returncode != 0
        assert "too long to read as release notes" in r.stderr
        assert "**A feature** that goes on" in r.stderr

    def test_an_indented_upgrade_note_counts_toward_its_entry(self, tmp_path):
        entry = "- Short.\n\n  **Upgrade note:** " + "more words here " * 20 + "\n"
        r = _run(tmp_path, _changelog(ANNOUNCEMENT + "### Fixed\n\n" + entry))
        assert r.returncode != 0
        assert "- Short." in r.stderr

    def test_more_than_ten_upgrade_entries(self, tmp_path):
        prose = ANNOUNCEMENT.split("**Before you upgrade.**")[0]
        items = "".join(f"- Do thing {i}.\n" for i in range(11))
        r = _run(tmp_path, _changelog(prose + "**Before you upgrade.**\n\n" + items + "\n" + CANONICAL_SECTIONS))
        assert r.returncode != 0
        assert "11 entries" in r.stderr

    def test_a_section_over_the_size_limit(self, tmp_path):
        bullets = "".join(f"- Entry {i} with a few words in it.\n" for i in range(700))
        r = _run(tmp_path, _changelog(ANNOUNCEMENT + "### Fixed\n\n" + bullets))
        assert r.returncode != 0
        assert "characters; keep it under 20000" in r.stderr

    def test_commit_links_do_not_count(self, tmp_path):
        links = ", ".join(f"[{n:09x}]({COMMIT_URL}{n:09x})" for n in range(3))
        entry = "- " + "word " * 48 + f"end. ({links})\n"
        assert len(entry) * 60 > 20000
        r = _run(tmp_path, _changelog(ANNOUNCEMENT + "### Added\n\n" + entry * 60))
        assert r.returncode == 0, r.stderr


REPO_URL = "https://github.com/istota-project/istota"
COMMIT_URL = f"{REPO_URL}/commit/"


def _git(repo, *args):
    r = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
         "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo, capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _commit(repo, name, text, subject):
    (repo / name).parent.mkdir(exist_ok=True)
    (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", subject)
    return _git(repo, "rev-parse", "--short=9", "HEAD")


@pytest.fixture
def released(tmp_path):
    """A repository with a release, and the short hash of the released commit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    old = _commit(repo, "CHANGELOG.md", _changelog(""), "start")
    _git(repo, "tag", "v0.40.1")
    return repo, old


class TestTheCommitLinks:
    def _check(self, repo, body):
        m = re.search(r"<<'COMMIT_LINKS_CHECK'\n(.*?)\nCOMMIT_LINKS_CHECK\n", RELEASE_SH.read_text(), re.S)
        assert m, "the commit link check is no longer a heredoc in scripts/release.sh"
        (repo / "CHANGELOG.md").write_text(_changelog(body))
        return subprocess.run([sys.executable, "-c", m.group(1), REPO_URL], cwd=repo, capture_output=True, text=True)

    def test_a_commit_of_this_release_passes(self, released):
        repo, _ = released
        new = _commit(repo, "src/a.py", "1", "a: do a thing")
        r = self._check(repo, f"{ANNOUNCEMENT}### Added\n\n- A thing. ([{new}]({COMMIT_URL}{new}))\n")
        assert r.returncode == 0, r.stderr

    def test_a_section_without_links_passes(self, released):
        r = self._check(released[0], ANNOUNCEMENT + CANONICAL_SECTIONS)
        assert r.returncode == 0, r.stderr

    def test_an_older_release_s_commit_is_refused(self, released):
        repo, old = released
        r = self._check(repo, f"### Added\n\n- A thing. ([{old}]({COMMIT_URL}{old}))\n")
        assert r.returncode != 0
        assert f"{old} was released before, in v0.40.1" in r.stderr

    def test_an_unknown_commit_is_refused(self, released):
        r = self._check(released[0], f"### Added\n\n- A thing. ([abcdef123]({COMMIT_URL}abcdef123))\n")
        assert r.returncode != 0
        assert "abcdef123 is not in this checkout's history" in r.stderr

    def test_a_link_to_an_issue_is_refused(self, released):
        r = self._check(released[0], "### Added\n\n- A thing. ([#12](https://tracker.example/issues/12))\n")
        assert r.returncode != 0
        assert "https://tracker.example/issues/12" in r.stderr

    def test_a_link_in_the_announcement_is_refused(self, released):
        repo, _ = released
        new = _commit(repo, "src/a.py", "1", "a: do a thing")
        r = self._check(repo, f"You can do a thing ([{new}]({COMMIT_URL}{new})).\n\n{CANONICAL_SECTIONS}")
        assert r.returncode != 0
        assert "a link in the announcement" in r.stderr

    def test_it_runs_with_no_announcement_required(self):
        text = RELEASE_SH.read_text()
        assert text.index("COMMIT_LINKS_CHECK") < text.index('if [ "$REQUIRE_ANNOUNCEMENT" = 1 ]')


class TestTheTrace:
    """`scripts/trace-changelog.py` in a repository of its own."""

    def _trace(self, repo, *args):
        script = repo / "scripts" / "trace-changelog.py"
        script.parent.mkdir(exist_ok=True)
        script.write_text((REPO / "scripts" / "trace-changelog.py").read_text())
        r = subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return r.stdout

    def test_it_names_an_entry_s_commit_and_merge_and_what_has_no_entry(self, released):
        repo, _ = released
        _git(repo, "checkout", "-q", "-b", "job/a")
        _commit(repo, "src/a.py", "1", "a: do a thing")
        entry = _commit(repo, "CHANGELOG.md", _changelog("### Added\n\n- A thing.\n"), "docs: describe the thing")
        _git(repo, "checkout", "-q", "main")
        _git(repo, "merge", "-q", "--no-ff", "-m", "Merge job/a: a thing", "job/a")
        merge = _git(repo, "rev-parse", "--short=9", "HEAD")
        silent = _commit(repo, "src/b.py", "1", "b: change something quietly")
        _commit(repo, "tests/test_b.py", "1", "tests: cover b")

        listed, missing = self._trace(repo).split("with no entry")
        assert "### Added\n\n- A thing." in listed
        assert f"{entry} docs: describe the thing\n        landed in {merge} Merge job/a: a thing" in listed
        assert f"{silent} b: change something quietly" in missing
        assert "a: do a thing" not in missing, "its merge has an entry"
        assert "cover b" not in missing

    def test_the_links_it_writes_pass_the_release_check(self, released):
        repo, _ = released
        new = _commit(repo, "src/a.py", "1", "a: do a thing")
        body = f"{ANNOUNCEMENT}### Added\n\n- A thing. ({new})\n- Another (1234567 of them).\n"
        (repo / "CHANGELOG.md").write_text(_changelog(body))
        assert "1 entries" in self._trace(repo, "--link")
        text = (repo / "CHANGELOG.md").read_text()
        assert f"- A thing. ([{new}]({COMMIT_URL}{new}))\n- Another (1234567 of them).\n" in text
        body = text.split("## [Unreleased]\n\n")[1].split("## [0.40.1]")[0]
        r = TestTheCommitLinks()._check(repo, body)
        assert r.returncode == 0, r.stderr
