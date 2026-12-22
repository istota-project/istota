# What pre-commit and commit-msg share: whether a scan that cannot run refuses
# or warns, and how each scanner's absence is found and reported. Sourced, never
# run; git ignores a file here that is not named for a hook.

# Whether a scanner that cannot run aborts the commit or merely warns.
#
# A human at a workstation gets the warning: refusing their commit because
# something is missing from their laptop is how a hook ends up bypassed for
# good. An unattended commit gets the refusal — nobody is there to read a
# warning, and half a gate is not a gate.
#
# Three markers, because the daemon spawns unattended shells three ways and no
# single variable covers all of them. ISTOTA_SANDBOXED is set for every task
# the model runs *where the sandbox is really in effect*; DEVELOPER_REPOS_DIR
# additionally covers an admin task on a developer-configured deployment, which
# since the per-user repos split is exactly the set of tasks with a checkout to
# commit from; and the daemon sets PRECOMMIT_SCANS_REQUIRED=1 itself for cron
# `command` jobs and heartbeat shell commands, which on an unsandboxed shape
# carry neither of the other two.
scans_required=0
if [ -n "${ISTOTA_SANDBOXED:-}" ] || [ -n "${DEVELOPER_REPOS_DIR:-}" ]; then
  scans_required=1
fi

# The override, in both directions. An unrecognised value is the one mistake
# that must not pass quietly: `PRECOMMIT_SCANS_REQUIRED=true` is somebody
# opting *in* to the scans, and silently leaving it at the default would give
# them the opposite of what they asked for.
case "${PRECOMMIT_SCANS_REQUIRED:-}" in
  "") ;;
  1|true|yes|on) scans_required=1 ;;
  0|false|no|off) scans_required=0 ;;
  *)
    echo "  WARNING: PRECOMMIT_SCANS_REQUIRED='$PRECOMMIT_SCANS_REQUIRED' is not"
    echo "  one of 1/0/true/false/yes/no/on/off — demanding the scans, which is"
    echo "  the safe reading of an unclear setting."
    scans_required=1
    ;;
esac

# Sets gitleaks_problem, empty when `gitleaks <subcommand>` can run.
#
# Why this is a capability probe and not a version comparison: `gitleaks git`
# and `gitleaks stdin` replaced `detect`/`protect` in 8.19, and Debian 13 still
# ships 8.16. On that binary a scan exits nonzero for an unknown subcommand,
# which is indistinguishable from a real finding to a hook reading only the exit
# status — so `apt install gitleaks` would buy a hook that refuses every commit
# and blames a secret that was never in the diff. Asking the binary whether it
# has the subcommand answers the question directly, and does not care how a
# distributor stamped its version string.
probe_gitleaks() {  # probe_gitleaks <subcommand>
  gitleaks_problem=""
  if ! command -v gitleaks &>/dev/null; then
    gitleaks_problem="is not installed"
  elif ! gitleaks "$1" --help >/dev/null 2>&1; then
    gitleaks_problem="has no \`$1\` subcommand, so it predates 8.19 and is too old"
  fi
}

# Returns 1 when the commit is to be refused.
report_gitleaks_problem() {
  if [ "$scans_required" -eq 1 ]; then
    echo ""
    # Deliberately no override hint here. This branch is reached only when
    # nobody is watching, so the only reader is the automated committer the
    # refusal is aimed at — printing its own way past it would make the gate
    # advisory against exactly the actor it exists to bind. The operator, who
    # is the one meant to act on this, finds the override in
    # docs/development/secret-scanning.md.
    echo "  ERROR: gitleaks $gitleaks_problem, so the credential scan did not run."
    echo "  Refusing the commit rather than passing it on the private-data scan"
    echo "  alone: that one matches patterns somebody wrote down, not secret shape."
    echo "  This is a broken install on this host, not something to work around."
    echo "  Stop and report it — see docs/development/secret-scanning.md."
    echo ""
    return 1
  fi
  echo "  WARNING: gitleaks $gitleaks_problem, skipping secret scan"
  echo "  Install: brew install gitleaks (macOS), or the release tarball from"
  echo "  https://github.com/gitleaks/gitleaks/releases (Linux — not the Debian"
  echo "  package, which predates the subcommands these hooks need)."
  echo "  PRECOMMIT_SCANS_REQUIRED=1 makes this abort the commit instead."
  return 0
}

# The same silence as a missing gitleaks, one scanner over. That one is
# committed and executable in a normal checkout, so reaching here means a lost
# mode bit, a truncated tree or a branch older than the hook running over it —
# not a thing to shrug at when nobody is watching the output.
# Returns 1 when the commit is to be refused.
report_scanner_problem() {  # report_scanner_problem <what is wrong with it>
  if [ "$scans_required" -eq 1 ]; then
    echo ""
    echo "  ERROR: scripts/check-private-data.sh $1,"
    echo "  so the private-data scan did not run. Refusing the commit."
    echo "  Stop and report it — see docs/development/secret-scanning.md."
    echo ""
    return 1
  fi
  echo "  WARNING: scripts/check-private-data.sh $1, skipping"
  return 0
}
