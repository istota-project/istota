# Secret and private-data scanning

This repository is public. A pre-commit hook scans what you commit, twice, because two kinds of thing must stay out and one tool cannot find both:

- **Credentials**, such as API keys, passwords and tokens. [gitleaks](https://github.com/gitleaks/gitleaks) finds them by their shape and randomness.
- **Private data**, such as a real name, a production hostname, a path into a home directory or an account number. These have no common shape. `scripts/check-private-data.sh` looks for a list of patterns.

## Setup

```bash
brew install gitleaks          # macOS
scripts/setup.sh               # Switches the hook on, among other things
cp .private-data-local.example .private-data-local   # Then fill it in
```

On Linux, take a release from <https://github.com/gitleaks/gitleaks/releases> and put the program on your `PATH`. Do not use the Debian 13 package: it is 8.16, and the hook needs the `gitleaks git` command of 8.19.

A hook in the repository does nothing until `core.hooksPath` names its directory, and that setting belongs to one clone. `scripts/setup.sh` sets it, or do it yourself with `git config core.hooksPath .githooks`. The script also tells you if gitleaks is too old.

In a sandboxed task, `istota-dev clone` sets it each time it runs.

## What the hook does

`.githooks/pre-commit` runs two scans over the staged content:

1. `gitleaks git . --staged -c .gitleaks.toml`
2. `scripts/check-private-data.sh --staged`

If either finds something, there is no commit. Neither prints the value: that would put it in your terminal, and from there in a chat or an issue. The second prints the file, the line and the kind of pattern. To see what gitleaks found, run this, which does print the secret:

```bash
gitleaks git . --staged -v -c .gitleaks.toml
```

Both read the index and not your working copy. A leak that you staged and then removed from the file is still in the commit until you stage the file again.

## What the scans do not catch

A clean scan is not proof. The two scans do not look at:

- the commit message, the branch name or a file's name
- commits that are already made, or anything outside git, such as an issue or a merge request
- a real name, a hostname or any other private term that nobody put in `.private-data-local`
- a private term in other capitals. A pattern matches the case it is written in, so add the forms that occur
- binary files, lock files, installed packages and build output
- a line that looks like an example. The private-data scan takes a line with `xxxx`, `<your-token>`, `CHANGEME` or similar for a placeholder and skips all of it

gitleaks misses a credential with no known shape and little randomness, such as a password that is a word. Read your diff before you commit.

## The three pattern sources

`scripts/check-private-data.sh` takes its patterns from three places:

| Source | Committed | Holds |
| --- | --- | --- |
| `.private-data-patterns` | yes | Shapes that are private anywhere: payment cards, bank account numbers, Nextcloud app passwords, prefixes of API keys |
| `.private-data-local` | **no** | Your own terms: names, hostnames, account numbers |
| Your machine | no | The path of your home directory, and your git `user.email` |

Never commit the local file. In a public repository, a list of the terms to keep out tells a reader what to search the history for. `.private-data-local.example` is the empty form of it.

Your git name and the domain of the address are not searched for. Both are public, and `README.md` has them on purpose.

A pattern is an extended regular expression on one line, and a plain word is a valid one. The comment above a block is the label that a hit is reported under.

## Running it by hand

```bash
scripts/check-private-data.sh              # Staged content, as the hook does
scripts/check-private-data.sh --all        # Every tracked file, in a few seconds
scripts/check-private-data.sh path/to/file # Files as they are on disk
```

It exits 0 when it found nothing, 1 when it found something and 2 when it could not run. It needs bash 4 or later.

## False positives

1. **Narrow the pattern** in `.private-data-patterns` if it matches what it should not.
2. **Mark the line** with `private-data-ok`, anywhere on it. That exempts this line from the private-data scan only.

For gitleaks, `.gitleaks.toml` has allowlists for the made-up values in the tests. Add a shape or a path there, never a real secret. `CHANGELOG.md` is not on the list on purpose: text written from a terminal session is where a pasted credential ends up.

## When a scanner cannot run

A scanner can be missing, too old or broken. What the hook then does depends on who commits:

- **A person** gets a warning, and the commit goes through. Refusing it would teach people to switch the hook off.
- **An unattended shell** is refused, because nobody is there to read a warning.

The hook takes a shell for unattended if one of these is set:

| Variable | Set for |
| --- | --- |
| `ISTOTA_SANDBOXED` | A task in the sandbox |
| `DEVELOPER_REPOS_DIR` | An admin's task on an install with the developer feature |
| `PRECOMMIT_SCANS_REQUIRED=1` | Scheduled commands and heartbeat shell checks |

A refusal there means that the install is broken. Fix the install.

You can set `PRECOMMIT_SCANS_REQUIRED` yourself. `1`, `true`, `yes` or `on` demands both scans. `0`, `false`, `no` or `off` lets a commit through when a scanner cannot run, and a finding still stops it. Any other value warns and demands them. Prefer that to `git commit --no-verify`, which drops both scans.

## Tests

`tests/test_private_data_scan.py` gives each kind of pattern a value that must be found, and covers the marker and the placeholders. A pattern that stops matching reports a clean tree, so a new pattern needs such a value too.

## If something already leaked

Take the credential for stolen and **replace it first**. Rewriting the history is only cleanup.

```bash
brew install git-filter-repo
cp -R . ../istota-before-cleanup   # filter-repo rewrites every branch, so keep a whole copy

# Replace a value. Each line of the file is literal:SECRET==>[REDACTED]
git filter-repo --replace-text secrets-to-replace.txt --force

# Or remove a file from the whole history
git filter-repo --path path/to/file --invert-paths --force

git remote add origin <url>    # filter-repo removes the remotes
git push origin main --force
```

Keep the file with the value outside the repository. Delete it and the copy when you are done, because both still hold the secret.

Then push to every other remote, tell the others to clone again or to run `git reset --hard origin/main`, which discards their local commits, and ask the host to drop its cached views. A forced push does not remove a commit that a fork or a cached page still has.

When you ask for help, give file paths, line numbers and the names of rules, never the value.
