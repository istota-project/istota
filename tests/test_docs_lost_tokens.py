"""`scripts/docs-lost-tokens.py`, over a small repository. Deleted with the script."""

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "docs-lost-tokens.py"

BEFORE = """\
# Old

It also names `kept_in_mdx`.

Set `poll_interval` or `--only`, and read `/data/gone`.

```bash
istota doctor --only config
istota vanished --now
```

```toml
[talk]
dropped = 3
```

```text
sample output nobody tracks
```
"""

AFTER = """\
# New

The interval is `poll_interval`. The path /data/gone is only prose here.

```sh
istota doctor --only config
```
"""


def _git(root, *args):
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
        check=True, capture_output=True,
    )


def _run(root, *args):
    # The script takes its root from its own location, so it is copied in.
    script = root / "scripts" / SCRIPT.name
    script.parent.mkdir(exist_ok=True)
    script.write_text(SCRIPT.read_text())
    return subprocess.run(
        [sys.executable, str(script), *args], capture_output=True, text=True, check=False,
    )


def test_it_lists_what_went_and_only_that(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "old.md").write_text(BEFORE)
    _git(tmp_path, "init", "-q")
    (tmp_path / "docs" / "stays.mdx").write_text("Set `kept_in_mdx`.")
    _git(tmp_path, "add", "docs")
    _git(tmp_path, "commit", "-qm", "before")
    (tmp_path / "docs" / "old.md").unlink()
    (tmp_path / "docs" / "new.md").write_text(AFTER)

    result = _run(tmp_path, "HEAD")

    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "docs/old.md",
        "    /data/gone",
        "    istota vanished --now",
        "    [talk]",
        "    dropped = 3",
    ]


def test_a_base_that_is_not_a_commit_exits_2(tmp_path):
    _git(tmp_path, "init", "-q")
    result = _run(tmp_path, "no-such-commit")
    assert result.returncode == 2
    assert "not a commit" in result.stderr
