"""The scanner's local list: how its terms match, and where it is read from.

Every list here is invented and lives in a temporary repository. The real one
is never opened by a test: what it holds is what must not be printed.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCANNER = "scripts/check-private-data.sh"
LOCAL_LIST = ".private-data-local"
TERM = "Quackenbush"
EMAIL = "zebulon@invented.example"


def scan_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL="/dev/null", HOME="/somewhere/zebulon", LC_ALL="C")
    env.update(overrides)
    return env


def git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, env=scan_env()
    )


def scan(cwd: Path, *args: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", SCANNER, *args],
        capture_output=True, text=True, cwd=cwd, env=scan_env(**env),
    )


@pytest.fixture
def primary(tmp_path):
    repo = tmp_path / "primary"
    (repo / "scripts").mkdir(parents=True)
    for name in (SCANNER, ".private-data-patterns"):
        shutil.copy(REPO_ROOT / name, repo / name)
    (repo / ".gitignore").write_text(f"{LOCAL_LIST}\n")
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "scanner-test")
    git(repo, "config", "user.email", EMAIL)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "start")
    return repo


@pytest.fixture
def linked(primary, tmp_path):
    worktree = tmp_path / "linked"
    git(primary, "worktree", "add", "-q", str(worktree), "-b", "linked")
    return worktree


def stage(repo: Path, text: str, name: str = "note.txt") -> None:
    (repo / name).write_text(text)
    git(repo, "add", name)


class TestCase:
    @pytest.mark.parametrize("spelling", ["Quackenbush", "quackenbush", "QUACKENBUSH"])
    def test_a_local_term_matches_in_any_case(self, primary, spelling):
        (primary / LOCAL_LIST).write_text(f"# People\n\\b{TERM}\\b\n")
        stage(primary, f"first\npath = /srv/{spelling}/x\n")
        result = scan(primary, "--staged")
        assert result.returncode == 1, result.stdout
        assert "note.txt:2  [People]" in result.stdout
        assert TERM.lower() not in (result.stdout + result.stderr).lower()

    def test_a_non_ascii_term_matches_in_any_case_whatever_the_locale(self, primary):
        (primary / LOCAL_LIST).write_text("Żółwik\n")
        stage(primary, "mail for ŻÓŁWIK\n")
        assert scan(primary, "--staged").returncode == 1

    @pytest.mark.parametrize(
        "text", ["/SOMEWHERE/Zebulon/notes\n", "write to Zebulon@Invented.example\n"]
    )
    def test_the_derived_terms_match_in_any_case(self, primary, text):
        stage(primary, text)
        assert scan(primary, "--staged").returncode == 1

    def test_the_committed_shapes_keep_their_case(self, primary):
        """`\\b[A-Z]{2}[0-9]{2}...` without case is any lowercase hex-like id."""
        stage(primary, "id = de89370400440532013000\n")
        assert scan(primary, "--staged").returncode == 0

    def test_the_marker_exempts_a_term_in_another_case(self, primary):
        (primary / LOCAL_LIST).write_text(f"{TERM}\n")
        stage(primary, f"(c) {TERM.upper()} <!-- private-data-ok -->\n")
        assert scan(primary, "--staged").returncode == 0

    def test_the_readme_copyright_line_carries_the_marker_unseen(self):
        lines = (REPO_ROOT / "README.md").read_text().splitlines()
        copyright_lines = [line for line in lines if line.startswith("©")]
        assert len(copyright_lines) == 1
        assert copyright_lines[0].endswith("<!-- private-data-ok -->")


class TestAPlaceholderExemptsItselfOnly:
    @pytest.mark.parametrize(
        "beside", ["<br>", "1000000", "**** ", "CHANGEME", "token = xxxxxxxx"]
    )
    @pytest.mark.parametrize("private", [TERM, "ssn 123-45-6789"])  # private-data-ok
    def test_a_private_value_beside_one_is_found(self, primary, beside, private):
        (primary / LOCAL_LIST).write_text(f"{TERM}\n")
        stage(primary, f"{beside} {private} {beside}\n")
        result = scan(primary, "--staged")
        assert result.returncode == 1, result.stdout
        assert "note.txt:1" in result.stdout

    def test_a_local_term_in_angle_brackets_is_no_placeholder(self, primary):
        (primary / LOCAL_LIST).write_text(f"{TERM}\n")
        stage(primary, f"ssh <{TERM.lower()}.internal>\n")
        assert scan(primary, "--staged").returncode == 1

    def test_a_shape_made_of_a_placeholder_passes(self, primary):
        stage(primary, "glpat-xxxxxxxxxxxxxxxxxxxx\ncard 4000000000000000\n")
        assert scan(primary, "--staged").returncode == 0


class TestWhereTheListIsRead:
    def test_a_linked_worktree_uses_the_primary_checkouts_list(self, primary, linked):
        (primary / LOCAL_LIST).write_text(f"{TERM}\n")
        stage(linked, f"{TERM}\n")
        result = scan(linked, "--staged")
        assert result.returncode == 1, result.stdout
        assert "note.txt:1" in result.stdout

    def test_it_is_found_with_the_git_dir_a_hook_is_given(self, primary, linked):
        """git exports GIT_DIR to a hook in a linked worktree."""
        (primary / LOCAL_LIST).write_text(f"{TERM}\n")
        stage(linked, f"{TERM}\n")
        git_dir = str(primary / ".git" / "worktrees" / "linked")
        assert scan(linked, "--staged", GIT_DIR=git_dir).returncode == 1

    def test_a_worktrees_own_list_wins(self, primary, linked):
        (primary / LOCAL_LIST).write_text(f"{TERM}\n")
        (linked / LOCAL_LIST).write_text("Featherstonehaugh\n")
        stage(linked, f"{TERM}\n")
        result = scan(linked, "--staged")
        assert result.returncode == 0, result.stdout
        assert "this checkout" in result.stdout.splitlines()[-1]

    def test_the_final_line_says_which_list_was_used_and_names_no_path(
        self, primary, linked
    ):
        stage(primary, "clean\n")
        assert "no local list" in scan(primary, "--staged").stdout.splitlines()[-1]

        (primary / LOCAL_LIST).write_text(f"# People\n{TERM}\nFeatherstonehaugh\n")
        own = scan(primary, "--staged").stdout.splitlines()[-1]
        assert "local list: 2 pattern(s), this checkout" in own

        stage(linked, "clean\n")
        borrowed = scan(linked, "--staged").stdout.splitlines()[-1]
        assert "local list: 2 pattern(s), primary checkout" in borrowed
        assert str(primary) not in borrowed

    def test_a_list_that_cannot_be_used_stops_the_scan(self, primary):
        """One expression grep rejects made it reject them all, as "clean"."""
        (primary / LOCAL_LIST).write_text(f"fine\n{TERM}(\n")
        stage(primary, "ssn 123-45-6789\n")  # private-data-ok
        result = scan(primary, "--staged")
        assert result.returncode == 2, result.stdout
        assert "line 2" in result.stderr
        assert TERM not in result.stdout + result.stderr

    def test_a_list_that_is_not_a_file_stops_the_scan(self, primary):
        (primary / LOCAL_LIST).mkdir()
        stage(primary, "clean\n")
        assert scan(primary, "--staged").returncode == 2

    def test_setup_is_told_which_list_applies(self, primary, linked):
        assert scan(linked, "--local-list").stdout == "none\n"
        (primary / LOCAL_LIST).write_text(f"{TERM}\n")
        assert scan(linked, "--local-list").stdout == "primary checkout\n"
        assert scan(primary, "--local-list").stdout == "this checkout\n"


class TestEveryStagedFileIsRead:
    @pytest.mark.parametrize("mode", ["--staged", "--all"])
    def test_a_name_git_would_quote_is_not_skipped(self, primary, mode):
        stage(primary, "ssn 123-45-6789\n", "żółw.txt")  # private-data-ok
        assert scan(primary, mode).returncode == 1


    def test_a_file_that_replaces_a_link_is_not_skipped(self, primary):
        (primary / "note.txt").symlink_to("elsewhere")
        git(primary, "add", "note.txt")
        git(primary, "commit", "-qm", "link")
        (primary / "note.txt").unlink()
        stage(primary, "ssn 123-45-6789\n")  # private-data-ok
        assert scan(primary, "--staged").returncode == 1

    def test_a_file_named_like_standard_input_is_not_skipped(self, primary):
        stage(primary, "ssn 123-45-6789\n", "-")  # private-data-ok
        assert scan(primary, "--all").returncode == 1

    @pytest.mark.parametrize("locale", ["C", "C.UTF-8", "en_US.UTF-8"])
    @pytest.mark.parametrize("mode", ["--staged", "--message"])
    @pytest.mark.parametrize("text", [TERM, "ssn 123-45-6789"])  # private-data-ok
    @pytest.mark.parametrize("tail", [b" caf\xe9", b" caf\xe9 x"])
    def test_a_line_that_is_not_utf8_is_not_dropped(
        self, primary, locale, mode, text, tail
    ):
        """GNU grep drops such a line, and bash's `read` joins it to the next."""
        (primary / LOCAL_LIST).write_text(f"{TERM}\n")
        (primary / "note.txt").write_bytes(text.encode() + tail + b"\n")
        git(primary, "add", "note.txt")
        args = (mode,) if mode == "--staged" else (mode, "note.txt")
        result = scan(primary, *args, LC_ALL=locale)
        assert result.returncode == 1, result.stdout + result.stderr
        assert ":1  [" in result.stdout


class TestMessageMode:
    def test_the_committers_address_passes_in_a_trailer_only(self, primary, tmp_path):
        message = tmp_path / "MSG"
        message.write_text(f"subject\n\nSigned-off-by: Z <{EMAIL}>\n")
        assert scan(primary, "--message", str(message)).returncode == 0
        message.write_text(f"subject\n\nwrite to {EMAIL}\n")
        assert scan(primary, "--message", str(message)).returncode == 1
        (primary / LOCAL_LIST).write_text("zebulon\n")
        message.write_text(f"subject\n\nSigned-off-by: Z <{EMAIL}>\n")
        assert scan(primary, "--message", str(message)).returncode == 1

    def test_a_hit_is_reported_as_the_commit_message(self, primary, tmp_path):
        (primary / LOCAL_LIST).write_text(f"{TERM}\n")
        message = tmp_path / "MSG"
        message.write_text(f"subject\n\nfor {TERM.lower()}\n")
        result = scan(primary, "--message", str(message))
        assert result.returncode == 1
        assert "commit message:3" in result.stdout
        assert str(message) not in result.stdout

    @pytest.mark.parametrize("args", [(), ("/nonexistent/message",)])
    def test_a_message_that_cannot_be_read_is_not_clean(self, primary, args):
        assert scan(primary, "--message", *args).returncode == 2


class TestAScanThatCannotRunNeverSaysClean:
    """Exit 2 and no "clean", for everything that stops the scan part-way."""

    @staticmethod
    def refused(result: subprocess.CompletedProcess) -> None:
        assert result.returncode == 2, result.stdout + result.stderr
        assert "clean" not in result.stdout
        assert "check-private-data" in result.stderr

    @pytest.mark.parametrize(
        "args", [("--staged",), ("--all",), ("leak.txt",), ("--message", "leak.txt")]
    )
    def test_the_bash_macos_ships(self, primary, args):
        """3.2 has no `mapfile`; it ran on past the errors and said clean."""
        version = subprocess.run(
            ["/bin/bash", "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True
        )
        if version.stdout.strip() != "3":
            pytest.skip("/bin/bash is not 3.2 here")
        stage(primary, "ssn 123-45-6789\n", "leak.txt")  # private-data-ok
        result = subprocess.run(
            ["/bin/bash", SCANNER, *args],
            capture_output=True, text=True, cwd=primary, env=scan_env(),
        )
        self.refused(result)
        assert "4.4" in result.stderr

    def test_an_invalid_committed_pattern(self, primary):
        with (primary / ".private-data-patterns").open("a") as patterns:
            patterns.write("broken(\n")
        stage(primary, "ssn 123-45-6789\n")  # private-data-ok
        self.refused(scan(primary, "--staged"))

    @pytest.mark.parametrize("content", [None, "# comments only\n"])
    def test_no_committed_patterns(self, primary, content):
        """The two derived terms alone used to count as a pattern set."""
        patterns = primary / ".private-data-patterns"
        patterns.unlink()
        if content is not None:
            patterns.write_text(content)
        self.refused(scan(primary, "--all"))

    @pytest.mark.parametrize("mode", ["--staged", "--all"])
    def test_git_cannot_list_the_files(self, primary, mode):
        self.refused(scan(primary, mode, GIT_DIR="/nonexistent"))

    def test_git_cannot_say_which_list_applies(self, primary, linked):
        """"No local list" is an answer, and a failed git did not give it."""
        (primary / LOCAL_LIST).write_text(f"{TERM}\n")
        (linked / "note.txt").write_text(f"{TERM}\n")
        self.refused(scan(linked, "note.txt", GIT_DIR="/nonexistent"))

    @pytest.mark.requires_dac
    def test_a_tracked_file_behind_a_closed_directory(self, primary):
        (primary / "d" / "e").mkdir(parents=True)
        stage(primary, "ssn 123-45-6789\n", "d/e/note.txt")  # private-data-ok
        (primary / "d").chmod(0o000)
        try:
            result = scan(primary, "--all")
        finally:
            (primary / "d").chmod(0o755)
        self.refused(result)

    def test_a_staged_file_whose_content_git_cannot_read(self, primary):
        stage(primary, "ssn 123-45-6789\n")  # private-data-ok
        blob = subprocess.run(
            ["git", "-C", str(primary), "rev-parse", ":note.txt"],
            capture_output=True, text=True, check=True, env=scan_env(),
        ).stdout.strip()
        (primary / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
        self.refused(scan(primary, "--staged"))

    @pytest.mark.parametrize("name", ["no-such-file", "scripts"])
    def test_a_named_file_that_is_not_one(self, primary, name):
        self.refused(scan(primary, name))

    @pytest.mark.parametrize("fails_at", ["batch", "attribution", "filter"])
    def test_grep_fails_during_the_scan(self, primary, tmp_path, fails_at):
        stage(primary, "ssn 123-45-6789\n")  # private-data-ok
        option = {"batch": "-l", "attribution": "-n", "filter": "-av"}[fails_at]
        fake = tmp_path / "bin" / "grep"
        fake.parent.mkdir()
        fake.write_text(
            f'#!/bin/sh\n[ "$1" = "{option}" ] && exit 2\nexec {shutil.which("grep")} "$@"\n'
        )
        fake.chmod(0o755)
        path = f"{fake.parent}:{os.environ['PATH']}"
        self.refused(scan(primary, "--staged", PATH=path))

    def test_a_submodule_and_a_deleted_file_are_not_failures(self, primary):
        head = subprocess.run(
            ["git", "-C", str(primary), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=scan_env(),
        ).stdout.strip()
        git(primary, "update-index", "--add", "--cacheinfo", f"160000,{head},sub")
        assert scan(primary, "--staged").returncode == 0
        stage(primary, "clean\n")
        (primary / "note.txt").unlink()
        assert scan(primary, "--all").returncode == 0
