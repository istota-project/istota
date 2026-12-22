"""The commit-msg hook: the message is scanned as the content is (ISSUE-1410).

These drive real `git commit` and `git merge` runs. What the hook is handed,
and what git later strips from it, differ between an editor, `-m`, `-v` and a
merge, so a hand-made message file would test the test's idea of git.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TERM = "Quackenbush"
SSN = "123-45-6789"  # private-data-ok

STUB_GITLEAKS = """#!/usr/bin/env bash
[ "$2" = "--help" ] && exit 0
if [ "$1" = "stdin" ]; then
  cat > "$FAKE_GITLEAKS_INPUT"
  exit "${FAKE_GITLEAKS_EXIT:-0}"
fi
exit 0
"""
STUB_TOO_OLD = "#!/usr/bin/env bash\nexit 1\n"


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    for name in (
        ".githooks/pre-commit", ".githooks/commit-msg", ".githooks/scans-lib.sh",
        "scripts/check-private-data.sh", ".private-data-patterns", ".gitleaks.toml",
    ):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / name, root / name)
    (root / ".gitignore").write_text(".private-data-local\n")
    (root / ".private-data-local").write_text(f"# People\n{TERM}\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "bash").symlink_to(shutil.which("bash") or "/bin/bash")
    set_gitleaks(root, STUB_GITLEAKS)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "hook-test")
    git(root, "config", "user.email", "hook@invented.example")
    git(root, "config", "core.hooksPath", ".githooks")
    git(root, "add", "-A")
    commit(root, "start")
    return root


def set_gitleaks(root: Path, stub: str | None) -> None:
    target = root.parent / "bin" / "gitleaks"
    target.unlink(missing_ok=True)
    if stub is not None:
        target.write_text(stub)
        target.chmod(0o755)


def run_git(cwd: Path, *args: str, **env_overrides: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    for marker in ("DEVELOPER_REPOS_DIR", "ISTOTA_SANDBOXED", "PRECOMMIT_SCANS_REQUIRED"):
        env.pop(marker, None)
    # `cwd` may be a linked worktree; all of them are siblings of `bin`.
    base = cwd.parent
    env.update(
        PATH=f"{base / 'bin'}:/usr/bin:/bin",
        HOME="/somewhere/zebulon",
        GIT_CONFIG_GLOBAL="/dev/null",
        FAKE_GITLEAKS_INPUT=str(base / "gitleaks-input"),
    )
    env.update(env_overrides)
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env
    )


def git(cwd: Path, *args: str) -> str:
    result = run_git(cwd, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def commit(cwd: Path, message: str, *args: str, **env: str) -> subprocess.CompletedProcess:
    return run_git(cwd, "commit", "--allow-empty", "-m", message, *args, **env)


def edited_commit(root: Path, text: str, *args: str) -> subprocess.CompletedProcess:
    """Commit through an editor that puts ``text`` above git's template."""
    editor = root.parent / "editor.sh"
    addition = root.parent / "addition"
    addition.write_text(text)
    editor.write_text(
        f'#!/bin/sh\ncat "{addition}" "$1" > "$1.new" && mv "$1.new" "$1"\n'
    )
    editor.chmod(0o755)
    return run_git(root, "commit", "--allow-empty", *args, GIT_EDITOR=str(editor))


def head_subject(cwd: Path) -> str:
    return git(cwd, "log", "-1", "--format=%s").strip()


class TestTheMessageIsScanned:
    def test_a_clean_message_is_committed(self, repo):
        result = commit(repo, "area: do a thing")
        assert result.returncode == 0, result.stdout + result.stderr
        assert head_subject(repo) == "area: do a thing"

    @pytest.mark.parametrize("text", [TERM, TERM.lower(), SSN])
    def test_a_private_term_refuses_the_commit(self, repo, text):
        result = commit(repo, f"area: do a thing\n\nfor {text}")
        output = result.stdout + result.stderr
        assert result.returncode != 0
        assert "commit message:3" in output
        assert text.lower() not in output.lower()
        assert head_subject(repo) == "start"

    def test_the_marker_exempts_a_line(self, repo):
        assert commit(repo, f"area: x\n\nfor {TERM} private-data-ok").returncode == 0

    def test_a_linked_worktree_uses_the_primary_list(self, repo):
        linked = repo.parent / "linked"
        git(repo, "worktree", "add", "-q", str(linked), "-b", "linked")
        assert commit(linked, "area: clean").returncode == 0
        assert commit(linked, f"area: {TERM}").returncode != 0


class TestWhatGitStripsIsNotScanned:
    def test_the_editor_templates_comments_are_left_out(self, repo):
        (repo / f"{TERM}.txt").write_text("clean\n")
        git(repo, "add", "-A")
        result = edited_commit(repo, "area: add a file\n")
        assert result.returncode == 0, result.stdout + result.stderr

    def test_what_was_typed_above_the_template_is_scanned(self, repo):
        assert edited_commit(repo, f"area: x\n\n{TERM}\n").returncode != 0

    def test_the_diff_of_a_verbose_commit_is_left_out(self, repo):
        """Removing a private line is the commit that must not be refused."""
        (repo / "note.txt").write_text(f"{TERM} private-data-ok\n")
        git(repo, "add", "-A")
        commit(repo, "area: add")
        (repo / "note.txt").write_text(f"x\n{TERM}\n")
        assert run_git(repo, "commit", "-qam", "area: y", "--no-verify").returncode == 0
        (repo / "note.txt").write_text("x\n")
        git(repo, "add", "-A")
        result = edited_commit(repo, "area: remove a line\n", "-v")
        assert result.returncode == 0, result.stdout + result.stderr
        assert head_subject(repo) == "area: remove a line"

    def test_a_hash_line_git_keeps_is_scanned(self, repo):
        """Without an editor git keeps the message's own `#` lines."""
        result = commit(repo, f"area: x\n\n# for {TERM}")
        assert result.returncode != 0

    def test_a_scissors_line_git_keeps_hides_nothing(self, repo):
        cut = "# ------------------------ >8 ------------------------"
        assert commit(repo, f"area: x\n\n{cut}\n{TERM}").returncode != 0

    def test_a_scissors_line_typed_into_an_editor_hides_nothing(self, repo):
        """git strips that line and keeps the rest, unless -v put it there."""
        cut = "# ------------------------ >8 ------------------------"
        assert edited_commit(repo, f"area: x\n\n{cut}\n{TERM}\n").returncode != 0

    def test_scissors_cleanup_cuts_nothing_without_an_editor(self, repo):
        git(repo, "config", "commit.cleanup", "scissors")
        cut = "# ------------------------ >8 ------------------------"
        assert commit(repo, f"area: x\n\n{cut}\n# y\n{TERM}").returncode != 0

    @pytest.mark.parametrize("locale", ["C", "C.UTF-8", "en_US.UTF-8"])
    def test_a_comment_that_is_not_utf8_does_not_take_the_next_line(self, repo, locale):
        message = repo / ".git" / "MSG"
        message.write_bytes(b"area: x\n\n# caf\xe9\nfor " + TERM.encode() + b"\n")
        result = run_git(
            repo, "hook", "run", "commit-msg", "--", ".git/MSG",
            GIT_EDITOR="vi", LC_ALL=locale,
        )
        assert result.returncode == 1
        assert "commit message:4" in result.stderr

    def test_a_configured_comment_character_is_followed(self, repo):
        git(repo, "config", "core.commentChar", ";")
        (repo / f"{TERM}.txt").write_text("clean\n")
        git(repo, "add", "-A")
        assert edited_commit(repo, "area: add a file\n").returncode == 0
        assert edited_commit(repo, f"area: x\n\n# {TERM}\n").returncode != 0

    def test_a_cleanup_mode_that_keeps_comments_is_followed(self, repo):
        git(repo, "config", "commit.cleanup", "whitespace")
        git(repo, "config", "commit.status", "false")
        assert edited_commit(repo, f"area: x\n\n# {TERM}\n").returncode != 0


class TestMerges:
    @pytest.fixture
    def branch(self, repo):
        git(repo, "checkout", "-q", "-b", "side")
        commit(repo, "area: on the side")
        git(repo, "checkout", "-q", "main")
        commit(repo, "area: on main")
        return repo

    def test_a_merge_commit_works(self, branch):
        result = run_git(branch, "merge", "--no-ff", "--no-edit", "side")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "check-private-data" in result.stdout + result.stderr
        assert len(git(branch, "log", "-1", "--format=%P").split()) == 2

    def test_a_merge_message_is_scanned(self, branch):
        result = run_git(branch, "merge", "--no-ff", "-m", f"Merge {TERM}", "side")
        assert result.returncode != 0
        assert head_subject(branch) == "area: on main"


class TestGitleaksReadsTheMessage:
    def test_it_is_given_the_message_without_what_git_strips(self, repo):
        assert edited_commit(repo, "area: x\n\nbody\n", "-v").returncode == 0
        seen = (repo.parent / "gitleaks-input").read_text()
        assert "area: x" in seen and "body" in seen
        assert "#" not in seen

    def test_a_finding_refuses_the_commit(self, repo):
        assert commit(repo, "area: x", FAKE_GITLEAKS_EXIT="1").returncode != 0


class TestAScanThatCannotRun:
    """The rule pre-commit has: a person is warned, an unattended shell refused."""

    @pytest.mark.parametrize("stub", [None, STUB_TOO_OLD])
    def test_gitleaks(self, repo, stub):
        set_gitleaks(repo, stub)
        self.check(repo, "gitleaks")

    def test_no_scanner(self, repo):
        (repo / "scripts" / "check-private-data.sh").unlink()
        self.check(repo, "check-private-data.sh")

    def test_a_scanner_from_before_this_hook(self, repo):
        """An absolute core.hooksPath runs one checkout's hooks over another's
        older tree, whose scanner has no message mode."""
        scanner = repo / "scripts" / "check-private-data.sh"
        scanner.write_text('#!/usr/bin/env bash\n[ "$1" = --staged ] || exit 2\n')
        self.check(repo, "check-private-data.sh")

    @staticmethod
    def check(repo: Path, named: str) -> None:
        # The hook alone: pre-commit would refuse first for most of these.
        message = repo / ".git" / "COMMIT_EDITMSG"
        message.write_text("area: x\n")
        outcomes = {}
        for label, env in (
            ("person", {}),
            ("sandboxed", {"ISTOTA_SANDBOXED": "1"}),
            ("required", {"PRECOMMIT_SCANS_REQUIRED": "true"}),
            ("released", {"ISTOTA_SANDBOXED": "1", "PRECOMMIT_SCANS_REQUIRED": "0"}),
        ):
            result = run_git(
                repo, "hook", "run", "commit-msg", "--", ".git/COMMIT_EDITMSG", **env
            )
            outcomes[label] = result.returncode
            # `git hook run` sends a hook's stdout to its own stderr.
            assert named in result.stderr, result.stdout + result.stderr
        assert outcomes == {"person": 0, "sandboxed": 1, "required": 1, "released": 0}

    def test_a_missing_message_file_is_refused(self, repo):
        result = run_git(repo, "hook", "run", "commit-msg", "--", "gone")
        assert result.returncode == 1
        assert "no message file" in result.stdout + result.stderr
