#!/bin/bash
# Setup script for istota

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

cd "$PROJECT_DIR"

echo "Setting up istota..."

# Configure git hooks: pre-commit scans the staged content, commit-msg the
# message, both for secrets and private data.
echo "Configuring git hooks..."
git config core.hooksPath .githooks
echo "  Git hooks configured"

# Presence is not enough to report the gate as armed: `gitleaks git` arrived in
# 8.19 and Debian 13 ships 8.16, so an apt-installed binary is present, looks
# fine here, and fails at the first commit. Probe the subcommand the hook
# actually calls. commit-msg calls `gitleaks stdin`, which came in the same
# release.
if ! command -v gitleaks &> /dev/null; then
    gitleaks_problem="not found"
elif ! gitleaks git --help &> /dev/null; then
    gitleaks_problem="too old (no \`git\` subcommand — that arrived in 8.19)"
else
    gitleaks_problem=""
fi

if [ -n "$gitleaks_problem" ]; then
    echo "  WARNING: gitleaks $gitleaks_problem"
    echo "  Half the commit gate is inactive: the private-data scan matches"
    echo "  patterns somebody wrote down, and gitleaks is what catches a"
    echo "  credential by shape and entropy. Nothing else covers that."
    echo "  Install: brew install gitleaks (macOS), or the release tarball from"
    echo "  https://github.com/gitleaks/gitleaks/releases (Linux)"
fi

# A linked worktree uses the primary checkout's list, so ask the scanner. It
# also refuses here, with the reason, where it could not run at a commit.
if ! local_list="$(scripts/check-private-data.sh --local-list)"; then
    echo "  WARNING: the private-data scan cannot run, so every commit is refused"
elif [ "$local_list" = "none" ]; then
    echo "  No .private-data-local yet — copy .private-data-local.example and add"
    echo "  your own names, hostnames and account numbers (the file is gitignored)"
fi

# Check for uv
if ! command -v uv &> /dev/null; then
    echo "Error: uv not found. Install it with: curl -LsSf https://astral.sh/uv/install.sh | sh"
    exit 1
fi

# Create virtual environment and install dependencies. The Python is the one in
# `.python-version`: a newer one has no wheel for some pinned packages, and
# beancount's source build needs a bison that macOS does not have.
#
# Not a bare `uv sync`: that installs the base dependencies only, and the suite
# needs eight of the optional groups (click from money, fastapi from location
# and web, and so on). A bare sync leaves several hundred ModuleNotFoundError
# collection errors, which is a big enough number to read as a broken checkout
# rather than as a missing package.
#
# `test` is `all` minus the two heavy ML extras — memory-search (torch,
# sentence-transformers) and whisper (faster-whisper, av, onnxruntime). The
# suite runs clean without them, at 291 MB against 1.1 GB; the one test that
# needs them carries the `ml` marker and is deselected by default. Add
# --all-extras if you want that test, or the real libraries to hand-test with.
# See docs/development/testing.md.
#
# No --group flag: uv installs the default groups, so `dev` — pytest, its
# plugins, jinja2, psutil, ruff and mypy — arrives with this. That is why ruff belongs
# in the group rather than in an extra: `ruff check` is a documented
# verification step and until ISSUE-301 this command installed no linter at all.
echo "Installing dependencies..."
uv sync --extra test

# Create config from example if it doesn't exist
if [ ! -f "config/config.toml" ]; then
    cp config/config.example.toml config/config.toml
    echo "Created config/config.toml from example - please edit with your settings"
    # Only for a config made here: `init` migrates the database a config names
    # and writes to its workspace, and an existing one may name real ones.
    echo "Initializing database..."
    echo "  (workspace_path is not a folder yet, so a persona warning is expected)"
    uv run istota -c config/config.toml init
else
    echo "Kept config/config.toml. If its database does not exist: uv run istota init"
fi

# Create temp directory
mkdir -p /tmp/istota

echo ""
echo "Setup complete!"
echo ""
echo "This is a development checkout, not an install. For a machine you"
echo "actually want to run istota on, use install.sh — see"
echo "docs/how-to/install/ for the ways to install a deployment."
echo ""
echo "Next steps:"
echo "1. Edit config/config.toml (gitignored). Point workspace_path at a local"
echo "   folder, and set up a model backend:"
echo "   the claude CLI logged in for the default, or kind = \"native\" under"
echo "   [brain] with a provider and a model under [brain.native], and that"
echo "   provider's key in your environment. For provider = \"openrouter\" that is"
echo "   ISTOTA_PROVIDER_OPENROUTER_API_KEY."
echo "2. Run one task end to end:"
echo "     uv run istota task 'What time is it?' -u alice -x"
echo "3. Run the whole thing locally — scheduler and web in one process:"
echo "     uv run istota serve"
echo "   docs/development/setup.md has the config it needs."
echo ""
echo "Verification. Python and web/ are independent; run the half you touched."
echo "docs/development/testing.md says which tests to run, and"
echo "docs/development/test-tiers.md has the seven discretionary tiers"
echo "(linux, image, smoke, full, testbed, vm, upgrade)."
echo ""
echo "  scripts/qt                    # the edit loop, Python only; the first run here is the full suite"
echo "  uv run pytest tests/test_x.py -q   # before a commit: the files that cover the change"
echo "  ruff check --output-format concise src tests testbed \\"
echo "      docker/browser docker/devbox docker/istota scripts"
echo "  uv run mypy                   # types"
echo ""
echo "Frontend, if you touched web/ (needs npm --prefix web ci first):"
echo ""
echo "  npm --prefix web run lint:design"
echo "  npm --prefix web run check"
echo "  npm --prefix web run test -- --run src/routes/<area>/   # the route you touched"
echo "  npm --prefix web run format:check"
echo ""
echo "scripts/qt picks the tests from what each one executed last time. Do not"
echo "run pytest --testmon by hand: this repo's addopts carries a -m expression,"
echo "which switches testmon's selection off while looking like it worked."
echo "A change does not need the full suite. When somebody asks for it, wrap it"
echo "in scripts/qtest: both suites size their pool from cpu_count(), so"
echo "concurrent runs across worktrees fail on timeouts unrelated to the code."
