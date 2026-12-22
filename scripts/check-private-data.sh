#!/usr/bin/env bash
# Scan for private data that must never reach this public repo.
#
#   scripts/check-private-data.sh              # staged content (what the pre-commit hook runs)
#   scripts/check-private-data.sh --all        # every tracked file
#   scripts/check-private-data.sh FILE [FILE…] # named files, as they are on disk
#   scripts/check-private-data.sh --message FILE  # a commit message (the commit-msg hook)
#   scripts/check-private-data.sh --local-list    # which local list applies; no scan
#
# Patterns come from three places:
#   .private-data-patterns   committed, generic shapes only (cards, IBAN, key prefixes)
#   .private-data-local      gitignored, your own literals (names, hosts, account numbers)
#   derived at runtime       your home directory path and your git user.email
#
# The committed shapes match as written, because an IBAN or a key prefix is its
# case. The other two match in any case. A linked worktree with no local list of
# its own uses the primary checkout's.
#
# Exit 0 = clean, 1 = private data found, 2 = the scan could not run.
#
# Matches are reported as file:line plus the pattern that fired. The matched
# text is never printed — a scanner that echoes the secret puts it in your
# scrollback, and from there into a chat log.
#
# Exempt a line that legitimately matches by putting `private-data-ok` on it.

set -uo pipefail

# cannot_run <reason>: a scan that stopped part-way must not go on to "clean".
cannot_run() {
  echo "check-private-data: $1; the scan did not run" >&2
  exit 2
}

# macOS has 3.2, with no `mapfile` and no associative arrays.
if [ "${BASH_VERSINFO[0]}" -lt 4 ] \
    || { [ "${BASH_VERSINFO[0]}" -eq 4 ] && [ "${BASH_VERSINFO[1]}" -lt 4 ]; }; then
  cannot_run "needs bash 4.4 or newer first on PATH, this is $BASH_VERSION (macOS: brew install bash)"
fi

# This script handles bytes. In a UTF-8 locale bash's `read` takes the newline
# after a broken multibyte character for part of it, and a line is lost.
ambient_locale="${LC_ALL:-${LC_CTYPE:-${LANG:-C}}}"
export LC_ALL=C

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT" || exit 2

PATTERN_FILE=".private-data-patterns"
LOCAL_PATTERN_FILE=".private-data-local"
EXEMPT_MARKER="private-data-ok"

# Paths that are generated, vendored, or otherwise not ours to police.
SKIP_RE='^(node_modules/|web/node_modules/|\.venv/|dist/|\.ruff_cache/|\.mypy_cache/|\.pytest_cache/|web/build/)|(^|/)(uv\.lock|package-lock\.json)$'

# Terms too generic to denylist: matching one would flag most of the tree.
GENERIC_TERMS='^(user|users|admin|root|test|tests|dev|home|me|bot|alice|bob|carol|dana|localhost|ubuntu|debian|runner|build|ci|app|data|tmp|var)$'

# Documentation placeholders: "xxxxx-xxxxx-…", "glpat-xxxxxxxx", "<your-token>",
# "CHANGEME". One exempts a match it is part of, and nothing else on the line.
# Angle brackets make a placeholder of a shape only: a term of yours between
# them is still that term.
PLACEHOLDER_WORDS='x{4,}|X{4,}|0{6,}|\*{4,}|CHANGE[_-]?ME|REPLACE[_-]?ME|YOUR[_-][A-Za-z]+'
PLACEHOLDER_RE="($PLACEHOLDER_WORDS|<[A-Za-z0-9_. -]+>)"
LOCAL_PLACEHOLDER_RE="($PLACEHOLDER_WORDS)"

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; }

# --- collect patterns -------------------------------------------------------

patterns=()
pattern_labels=()
pattern_origins=()  # where a pattern was read, for one grep rejects
pattern_cases=()    # exact | any

add_pattern() {  # add_pattern <regex> <label> <origin> <exact|any>
  [ -n "${1:-}" ] || return 0
  patterns+=("$1")
  pattern_labels+=("$2")
  pattern_origins+=("$3")
  pattern_cases+=("$4")
}

# The local list is gitignored, so a linked worktree has none of its own.
# Reported as "this checkout" or "primary checkout", never as a path: a checkout
# usually sits in somebody's home directory.
local_list=""
local_list_from="none"

find_local_list() {
  local common_dir
  if [ -e "$LOCAL_PATTERN_FILE" ] || [ -L "$LOCAL_PATTERN_FILE" ]; then
    local_list="$LOCAL_PATTERN_FILE"
    local_list_from="this checkout"
    return 0
  fi
  if ! common_dir="$(git rev-parse --git-common-dir 2>/dev/null)"; then
    # An exported tree has no git and no other checkout. Anywhere else, not
    # knowing whether there is a list is not the same as having none.
    [ -e .git ] || [ -n "${GIT_DIR:-}" ] || return 0
    cannot_run "git could not say where the primary checkout is"
  fi
  common_dir="$(cd "$common_dir" 2>/dev/null && pwd)" \
    || cannot_run "the git directory cannot be entered"
  # A bare clone with worktrees has no primary checkout.
  [ "${common_dir##*/}" = ".git" ] || return 0
  common_dir="${common_dir%/.git}/$LOCAL_PATTERN_FILE"
  if [ -e "$common_dir" ] || [ -L "$common_dir" ]; then
    local_list="$common_dir"
    local_list_from="primary checkout"
  fi
}

# Patterns are labelled by the comment heading above them, so a hit says which
# class of data fired without printing the value that fired it.
read_pattern_file() {  # read_pattern_file <path> <fallback-label> <exact|any>
  local file="$1" fallback="$2" match_case="$3" line heading="" number=0
  [ -f "$file" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    number=$((number + 1))
    line="${line%%$'\r'}"
    case "$line" in
      '') heading=""; continue ;;
      '#'*)
        line="${line###}"
        line="${line# }"
        # First short comment of a block is its heading; a blank line ends the
        # block, which is what keeps the file's prose preamble out of a label.
        [ -z "$heading" ] && [ "${#line}" -le 60 ] && heading="$line"
        continue
        ;;
    esac
    add_pattern "$line" "${heading:-$fallback}" "$fallback, line $number" "$match_case"
  done < "$file"
}

# Runtime-derived identity. Only values that are private by construction: an
# absolute path into someone's home directory, and a personal address. The git
# user *name* and the mail *domain* are deliberately not derived — this project
# puts both in LICENSE and README on purpose.
derive_identity_patterns() {
  local home_path email escaped status

  home_path="${HOME:-}"
  if [ -n "$home_path" ] && [ "$home_path" != "/" ]; then
    local base="${home_path##*/}"
    if [ "${#base}" -ge 3 ] && ! grep -qiE "$GENERIC_TERMS" <<<"$base"; then
      escaped="$(regex_escape "$home_path")" || cannot_run "sed failed"
      add_pattern "$escaped" "local home directory path" "the home path" any
    fi
  fi

  email="$(git config --get user.email 2>/dev/null)"
  status="$?"
  [ "$status" -le 1 ] || cannot_run "git could not read user.email"  # 1 is unset
  if [ -n "$email" ] && [ "${email#*@}" != "$email" ]; then
    escaped="$(regex_escape "$email")" || cannot_run "sed failed"
    add_pattern "$escaped" "git user.email" "git user.email" any
  fi
}

regex_escape() { printf '%s' "$1" | sed -E 's/[][\\.^$*+?(){}|\/]/\\&/g'; }

find_local_list
if [ "${1:-}" = "--local-list" ]; then
  echo "$local_list_from"
  exit 0
fi
if [ -n "$local_list" ] && { [ ! -f "$local_list" ] || [ ! -r "$local_list" ]; }; then
  cannot_run "$LOCAL_PATTERN_FILE ($local_list_from) cannot be read"
fi

read_pattern_file "$PATTERN_FILE" "committed pattern" exact
committed_count="${#patterns[@]}"
# The derived terms alone would pass for a pattern set.
[ "$committed_count" -gt 0 ] || cannot_run "no patterns in $PATTERN_FILE"
[ -n "$local_list" ] && read_pattern_file "$local_list" "local pattern" any
local_count=$((${#patterns[@]} - committed_count))
derive_identity_patterns

if [ -n "$local_list" ]; then
  local_list_note="local list: $local_count pattern(s), $local_list_from"
else
  local_list_note="no local list"
fi

# Folding the case of a letter outside ASCII needs a UTF-8 locale, and a hook in
# a bare environment runs in C, where such a term matches only as it was typed.
fold_locale="$ambient_locale"
if [ "$(LC_ALL="$ambient_locale" locale charmap 2>/dev/null)" != "UTF-8" ]; then
  available_locales="$(locale -a 2>/dev/null || true)"
  for candidate in C.UTF-8 C.utf8 en_US.UTF-8 en_US.utf8; do
    if grep -qxF -- "$candidate" <<<"$available_locales"; then
      fold_locale="$candidate"
      break
    fi
  done
fi

tmp_dir="$(mktemp -d)" || cannot_run "no temporary directory"
trap 'rm -rf "$tmp_dir"' EXIT
{ : > "$tmp_dir/exact" && : > "$tmp_dir/any"; } || cannot_run "cannot write to $tmp_dir"
for j in "${!patterns[@]}"; do
  printf '%s\n' "${patterns[$j]}" >> "$tmp_dir/${pattern_cases[$j]}" \
    || cannot_run "cannot write to $tmp_dir"
done

# grep rejects a whole pattern file over one bad expression, and a rejected file
# matches nothing. Without this a typo in the local list reads as a clean tree.
grep_rejects() {  # grep_rejects <grep args…>
  LC_ALL="$fold_locale" grep -E "$@" /dev/null >/dev/null 2>&1
  [ "$?" -gt 1 ]
}
if grep_rejects -f "$tmp_dir/exact" || grep_rejects -i -f "$tmp_dir/any"; then
  for j in "${!patterns[@]}"; do
    if grep_rejects -e "${patterns[$j]}"; then
      echo "check-private-data: not a valid expression: ${pattern_origins[$j]}" >&2
    fi
  done
  cannot_run "a pattern was rejected"
fi

# --- collect targets --------------------------------------------------------

mode="staged"
files=()
case "${1:-}" in
  --all)    mode="all"; shift ;;
  --staged) mode="staged"; shift ;;
  --message) mode="message"; shift ;;
  -h|--help) usage; exit 0 ;;
  -*) cannot_run "unknown option $1" ;;
  ?*) mode="files" ;;
esac
[ "$mode" = "files" ] && files=("$@")

case "$mode" in
  # -z, or git quotes a name outside ASCII and the quoted name opens nothing.
  staged) list_files=(git diff --cached --name-only -z --diff-filter=ACMRT) ;;
  all)    list_files=(git ls-files -z) ;;
  message)
    if [ "$#" -ne 1 ] || [ ! -f "$1" ] || [ ! -r "$1" ]; then
      cannot_run "--message needs one readable file"
    fi
    ;;
esac
# Through a file, because the status of a process substitution is lost and a
# git that failed would read as nothing to scan.
if [ "$mode" = "staged" ] || [ "$mode" = "all" ]; then
  "${list_files[@]}" > "$tmp_dir/files" || cannot_run "git could not list the files"
  mapfile -d '' -t files < "$tmp_dir/files"
fi

# --- scan -------------------------------------------------------------------

# Scanning is two phases: resolve every target to a readable content file, then
# one batched grep to find which of them match anything at all. Only that last,
# usually empty, set pays for the per-pattern attribution loop.
#
# The batching is the difference between a scan that forks four processes per
# file and one that forks a handful in total — on a ~1200-file tree, 12s of
# mostly fork overhead against well under a second. The hook runs on every
# commit, so that cost is paid constantly.

found=0
scanned=0

# Parallel arrays: what a hit is reported as, and where its content actually
# lives. They differ only in staged mode, where content is the index blob
# rather than the worktree file.
display_paths=()
content_paths=()
blob_seq=0
binary_files="without-match"

# A file named `-` is standard input to grep.
as_path() { case "$1" in /*) printf '%s' "$1" ;; *) printf './%s' "$1" ;; esac; }

# Whether a path that is not a file is really absent, or behind a directory
# this user cannot search.
is_hidden() {
  local parent="$1"
  while [ "${parent%/*}" != "$parent" ]; do
    parent="${parent%/*}"
    [ -d "$parent" ] && { [ ! -x "$parent" ]; return; }
  done
  return 1
}

if [ "$mode" = "message" ]; then
  # A message is text whatever bytes it holds, and its path names a git dir.
  binary_files="text"
  scanned=1
  display_paths+=("commit message")
  content_paths+=("$(as_path "$1")")
fi

for file in "${files[@]}"; do
  [ -n "$file" ] || continue
  [[ "$file" =~ $SKIP_RE ]] && continue
  # Skip the pattern files themselves; a pattern is not an occurrence.
  case "$file" in
    "$PATTERN_FILE"|"$LOCAL_PATTERN_FILE"|"$LOCAL_PATTERN_FILE.example") continue ;;
  esac

  if [ "$mode" = "staged" ]; then
    # Materialize the index blob. Writing to a file rather than a shell
    # variable is what lets grep -I recognize (and skip) binary content
    # instead of choking on null bytes.
    content="$tmp_dir/$blob_seq"
    if ! git cat-file blob ":0:$file" > "$content" 2>/dev/null; then
      # A submodule is a commit of another repository, with no content here.
      case "$(git ls-files --stage -- ":(literal)$file" 2>/dev/null)" in
        160000\ *) continue ;;
      esac
      cannot_run "git could not read the staged content of $file"
    fi
    blob_seq=$((blob_seq + 1))
  else
    if [ ! -f "$file" ]; then
      # Tracked but deleted on disk, or a submodule or a link to a directory.
      [ "$mode" = "all" ] && ! is_hidden "$file" && continue
      cannot_run "not a file, or not reachable: $file"
    fi
    [ -r "$file" ] || cannot_run "not readable: $file"
    content="$(as_path "$file")"
  fi
  [ -s "$content" ] || continue

  scanned=$((scanned + 1))
  display_paths+=("$file")
  content_paths+=("$content")
done

use_match_case() {  # use_match_case <exact|any>: sets scan_options, scan_locale
  scan_options=(-E "--binary-files=$binary_files")
  scan_locale="C"
  if [ "$1" = "any" ]; then
    scan_options+=(-i)
    scan_locale="$fold_locale"
  fi
}

# Fast path, batched: one pass over every target per kind of case, with
# every pattern of that kind at once.
# `grep -l` reports matches by name, so a newline in a path would corrupt the
# result — those go one at a time instead.
declare -A has_match=()
batch=()
odd_names=()
for content in ${content_paths[@]+"${content_paths[@]}"}; do
  case "$content" in
    *$'\n'*) odd_names+=("$content") ;;
    *) batch+=("$content") ;;
  esac
done

jobs_at_once="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 4)"
for match_case in exact any; do
  [ -s "$tmp_dir/$match_case" ] || continue
  use_match_case "$match_case"
  if [ "${#odd_names[@]}" -gt 0 ]; then
    for content in "${odd_names[@]}"; do
      LC_ALL="$scan_locale" grep -q "${scan_options[@]}" \
        -f "$tmp_dir/$match_case" -- "$content" 2>/dev/null
      case "$?" in
        0) has_match["$content"]=1 ;;
        1) ;;
        *) cannot_run "grep failed" ;;
      esac
    done
  fi
  if [ "${#batch[@]}" -gt 0 ]; then
    # In parallel, because BSD grep takes half a minute over the tree with -i.
    # A result file per grep, so two of them cannot write into one name.
    if ! printf '%s\0' "${batch[@]}" \
        | LC_ALL="$scan_locale" xargs -0 -n 150 -P "$jobs_at_once" sh -c '
            hits="$(mktemp "$1/hits.XXXXXX")" || exit 1
            shift
            grep "$@" > "$hits" 2>/dev/null
            [ "$?" -le 1 ]' scan "$tmp_dir" \
            -l "${scan_options[@]}" -f "$tmp_dir/$match_case" --; then
      cannot_run "grep failed"
    fi
  fi
done

drop_lines() {  # drop_lines <variable> <text> <-F|-E|-iE> <pattern>
  local kept
  kept="$(printf '%s\n' "$2" | grep -av "$3" -e "$4")"
  [ "$?" -le 1 ] || cannot_run "grep failed"
  printf -v "$1" '%s' "$kept"
}

# Whether a pattern matches a line with its placeholders taken out. Each leaves a
# control character, so that the text on its two sides does not join up.
still_matches() {  # still_matches <pattern index> <line>
  local placeholder="$PLACEHOLDER_RE" rest
  [ "${pattern_cases[$1]}" = "any" ] && placeholder="$LOCAL_PLACEHOLDER_RE"
  [[ "$2" =~ $placeholder ]] || return 0
  rest="$(printf '%s\n' "$2" | sed -E "s/$placeholder/"$'\001'"/g")" || cannot_run "sed failed"
  printf '%s\n' "$rest" | LC_ALL="$scan_locale" grep "${scan_options[@]}" \
    --binary-files=text -e "${patterns[$1]}" >/dev/null 2>&1
  case "$?" in
    0) return 0 ;;
    1) return 1 ;;
    *) cannot_run "grep failed" ;;
  esac
}

for hits_file in "$tmp_dir"/hits.*; do
  [ -f "$hits_file" ] || continue
  while IFS= read -r hit_path; do
    has_match["$hit_path"]=1
  done < "$hits_file"
done

for i in "${!display_paths[@]}"; do
  file="${display_paths[$i]}"
  content="${content_paths[$i]}"
  [ -n "${has_match[$content]:-}" ] || continue

  lines_seen=0
  for j in "${!patterns[@]}"; do
    use_match_case "${pattern_cases[$j]}"
    # As text: the first pass left binaries out, and GNU grep drops a line with
    # a broken character from a file it is not told to read as text.
    matched="$(LC_ALL="$scan_locale" grep -n "${scan_options[@]}" --binary-files=text \
      -e "${patterns[$j]}" -- "$content" 2>/dev/null)"
    [ "$?" -le 1 ] || cannot_run "grep failed"
    [ -n "$matched" ] || continue
    lines_seen=1
    # The committer's own address in a trailer is in the commit's header as well,
    # and `git commit -s` writes one.
    if [ "$mode" = "message" ] && [ "${pattern_origins[$j]}" = "git user.email" ]; then
      drop_lines hits "$matched" -iE '^[0-9]+:[a-z-]+-by: '
      matched="$hits"
    fi
    drop_lines hits "$matched" -F "$EXEMPT_MARKER"
    [ -n "$hits" ] || continue
    while IFS= read -r hit; do
      [ -n "$hit" ] || continue
      still_matches "$j" "${hit#*:}" || continue
      printf '  %s:%s  [%s]\n' "$file" "${hit%%:*}" "${pattern_labels[$j]}"
      found=$((found + 1))
    done <<< "$hits"
  done
  # The first pass matched this file, so some pattern has a line in it.
  [ "$lines_seen" -eq 1 ] || cannot_run "a match in $file could not be located"
done

if [ "$found" -gt 0 ]; then
  echo ""
  echo "  ERROR: private data detected in $found location(s)."
  echo "  The value itself is not printed — open the file:line above to see it."
  echo ""
  echo "  If the match is a false positive, put the marker '$EXEMPT_MARKER' on that line,"
  echo "  or narrow the pattern in $PATTERN_FILE / $LOCAL_PATTERN_FILE."
  echo "  See docs/development/secret-scanning.md"
  echo ""
  echo "check-private-data: refused (${scanned} file(s), ${#patterns[@]} pattern(s); $local_list_note)"
  exit 1
fi

echo "check-private-data: clean (${scanned} file(s), ${#patterns[@]} pattern(s); $local_list_note)"
exit 0
