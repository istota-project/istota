# Secret and private-data scanning

This repository is public. Two hooks scan what you commit and the message you give it. Each uses two tools, because two kinds of thing must stay out and one tool cannot find both:

- **Credentials**, such as API keys, passwords and tokens. [gitleaks](https://github.com/gitleaks/gitleaks) finds them by their shape and randomness.
- **Private data**, such as a real name, a production hostname, a path into a home directory or an account number. These have no common shape. `scripts/check-private-data.sh` looks for a list of patterns.

## Setup

```bash
brew install gitleaks bash     # macOS, whose own Bash is too old
scripts/setup.sh               # Switches the hooks on, among other things
cp .private-data-local.example .private-data-local   # Then fill it in
```

On Linux, take a release from <https://github.com/gitleaks/gitleaks/releases> and put the program on your `PATH`. Do not use the Debian 13 package: it is 8.16, and the hooks need the `gitleaks git` and `gitleaks stdin` commands of 8.19.

A hook in the repository does nothing until `core.hooksPath` names its directory, and that setting belongs to one clone. `scripts/setup.sh` sets it, or do it yourself with `git config core.hooksPath .githooks`. The script also tells you if gitleaks is too old.

In a sandboxed task, `istota-dev clone` sets it each time it runs.

## What the hook does

`.githooks/pre-commit` runs two scans over the staged content:

1. `gitleaks git . --staged -c .gitleaks.toml`
2. `scripts/check-private-data.sh --staged`

`.githooks/commit-msg` then runs `gitleaks stdin` and `scripts/check-private-data.sh --message` over the commit message, a merge commit's too. It leaves out what git takes out of the message: the comment lines of an open editor, and the diff that `git commit -v` shows below them. Your message is not lost when it is refused. The hook names the file that has it. Your git `user.email` may stand in a trailer such as `Signed-off-by:`, because the commit names it anyway.

If either finds something, there is no commit. Neither prints the value: that would put it in your terminal, and from there in a chat or an issue. The second prints the file, the line and the kind of pattern. To see what gitleaks found, run this, which does print the secret:

```bash
gitleaks git . --staged -v -c .gitleaks.toml
```

The scans of the content read the index and not your working copy. A leak that you staged and then removed from the file is still in the commit until you stage the file again.

## What the scans do not catch

A clean scan is not proof. The two scans do not look at:

- the branch name or a file's name
- commits that are already made, or anything outside git, such as an issue or a merge request
- a real name, a hostname or any other private term that nobody put in `.private-data-local`
- binary files, lock files, installed packages and build output
- a value that looks like an example. The private-data scan passes a match that has a placeholder in it: `xxxx`, `****`, six zeros in a row, `CHANGEME`, `REPLACEME` or `YOUR_…`, and for the shapes also a word in angle brackets such as `<token>`. The rest of the line is still searched. A real number with six zeros in a row passes

gitleaks misses a credential with no known shape and little randomness, such as a password that is a word. Read your diff before you commit.

## The three pattern sources

`scripts/check-private-data.sh` takes its patterns from three places:

| Source | Committed | Holds |
| --- | --- | --- |
| `.private-data-patterns` | yes | Shapes that are private anywhere: payment cards, bank account numbers, Nextcloud app passwords, prefixes of API keys |
| `.private-data-local` | **no** | Your own terms: names, hostnames, account numbers |
| Your machine | no | The path of your home directory, and your git `user.email` |

Never commit the local file. In a public repository, a list of the terms to keep out tells a reader what to search the history for. `.private-data-local.example` is the empty form of it.

One local file in your main checkout is enough: a linked worktree uses it, unless the worktree has a local file of its own. A worktree of a bare clone finds none. The last line of a scan says which was used, or `no local list`.

Your own terms and the two from your machine match in any capitals. The shapes in `.private-data-patterns` match only as written, because in other capitals they also match hashes and test keys.

Your git name and the domain of the address are not searched for. Both are public, and `README.md` has them on purpose.

A pattern is an extended regular expression on one line, and a plain word is a valid one. The comment above a block is the label that a hit is reported under.

## Running it by hand

```bash
scripts/check-private-data.sh              # Staged content, as the hook does
scripts/check-private-data.sh --all        # Every tracked file, in a few seconds
scripts/check-private-data.sh path/to/file # Files as they are on disk
scripts/check-private-data.sh --message path/to/message   # A commit message
scripts/check-private-data.sh --local-list # Which local file applies, without a scan
```

It exits 0 when it found nothing, 1 when it found something and 2 when it could not run. It says `clean` only with 0.

It cannot run with an invalid expression in a pattern file, for example, or with a file it cannot read. It also needs Bash 4.4 or later as the first `bash` on your `PATH`, and macOS has 3.2. In each case it says why, and the hooks refuse the commit.

## False positives

1. **Narrow the pattern** in `.private-data-patterns` if it matches what it should not.
2. **Mark the line** with `private-data-ok`, anywhere on it. That exempts this line from the private-data scan only.

For gitleaks, `.gitleaks.toml` has allowlists for the made-up values in the tests. Add a shape or a path there, never a real secret. `CHANGELOG.md` is not on the list on purpose: text written from a terminal session is where a pasted credential ends up.

## When a scanner cannot run

If gitleaks is missing or too old, or `scripts/check-private-data.sh` is missing, not executable or from before the message scan, it depends on who commits:

- **A person** gets a warning, and the commit goes through. Refusing it would teach people to switch the hooks off.
- **An unattended shell** is refused, because nobody is there to read a warning.

Any other failure refuses the commit for everyone. A broken `.gitleaks.toml`, for example, makes gitleaks fail, and a hook cannot tell that from a finding.

The hooks take a shell for unattended if one of these is set:

| Variable | Set for |
| --- | --- |
| `ISTOTA_SANDBOXED` | A task in the sandbox |
| `DEVELOPER_REPOS_DIR` | The task of a user who may develop, on an install with the developer feature |
| `PRECOMMIT_SCANS_REQUIRED=1` | Scheduled commands and heartbeat shell checks |

A refusal there means that the install is broken. Fix the install.

You can set `PRECOMMIT_SCANS_REQUIRED` yourself. `1`, `true`, `yes` or `on` demands both scans. `0`, `false`, `no` or `off` lets a commit through when a scanner is missing or too old. A finding, or a scanner that fails, still stops it. Any other value warns and demands them. Prefer that to `git commit --no-verify`, which drops both scans.

## Tests

`tests/test_private_data_scan.py` gives each kind of pattern a value that must be found, and covers the marker and the placeholders. A pattern that stops matching reports a clean tree, so a new pattern needs such a value too. `tests/test_private_data_local_list.py` covers the local file and every way a scan can fail to run, and `tests/test_commit_msg_hook.py` the message, with real commits and merges. Both use invented terms.

## If something already leaked

Take the credential for stolen and **replace it first**. Rewriting the history is only cleanup: other people's clones, forks and the host's own copies keep the old commits.

1. Clone the repository again, so that your own clone stays as it was until you are done. A fresh clone has every branch and tag of the remote. A branch that is only in your clone, or only on another remote, is not in it, so push or fetch that branch first.

    ```bash
    brew install git-filter-repo
    git clone <url> ../istota-cleanup
    cd ../istota-cleanup
    ```

2. Rewrite the history. The file has one line for each value, `literal:SECRET==>[REDACTED]`, and is outside every repository. The first option changes files, the second the messages of commits and tags:

    ```bash
    git filter-repo --replace-text ../secrets-to-replace.txt --replace-message ../secrets-to-replace.txt
    ```

    To remove a whole file from the history instead, use `git filter-repo --path path/to/file --invert-paths`.

3. Replace every branch and every tag. `git filter-repo` removed the remote `origin`, so add it again:

    ```bash
    git remote add origin <url>
    git push --force --all origin
    git push --force --tags origin
    ```

    Then add each other remote and do the same two pushes there. The host may refuse a protected branch or tag until you lift the protection.

4. Sign the release tags again. The rewrite takes the signatures off, and `istota-stack update` refuses a release without one.
5. Delete every old clone, yours too, and clone again. A pull or a merge from an old clone brings the old commits back.
6. Ask the host to delete its cached views and the commits of merge requests and pull requests, which a push does not change.
7. Delete the file with the values.

When you ask for help, give file paths, line numbers and the names of rules, never the value.
