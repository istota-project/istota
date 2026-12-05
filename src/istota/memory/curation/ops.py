"""Op application for op-based USER.md curation.

`apply_ops(doc, ops)` returns `(new_doc, applied, rejected)`. Operates on a
deep copy of `doc`; the input is never mutated. Each op is independently
validated and applied — bad ops accumulate in `rejected` while good ones still
apply. The applier never raises on a malformed op.

For DB-aware ops (currently `add_fact`, which writes to `knowledge_facts`),
use the sibling `apply_ops_with_db()`. Keeps `apply_ops()` pure for callers
that only need file ops.

Four helpers below — `insert_bullet_in_region`, `find_unique_bullet`,
`normalize_to_bullet`, `validate_appendable_line` — are module API rather than
private, and the reason has expired. They were promoted for `overlay.py`, which
re-expressed these ops over a flat per-skill overlay so the two documents could
not drift on what a bullet is or where an appended one lands. ISSUE-343 deleted
that module with the overlay write verbs, so all four now have no caller outside
this file. Left public rather than re-privatized in the same change: the rename
back is churn across every call site here for no behavioural gain, and USER.md
op semantics never depended on their visibility either way.

Op shapes
---------
- append:      {"op": "append", "heading": str, "line": str,
                "subheading": str | None}
                (omit subheading → top region; set it → under that `### …`)
- add_heading: {"op": "add_heading", "heading": str, "lines": list[str]}
- remove:      {"op": "remove", "heading": str, "match": str}
                (matches any bullet in the section, subsections included)
- replace:     {"op": "replace", "heading": str, "match": str, "line": str}
                (rewrites the single matching bullet in place)
- remove_heading: {"op": "remove_heading", "heading": str}
                (drops the whole `## ` section)
- remove_subheading: {"op": "remove_subheading", "heading": str,
                "subheading": str}
                (drops a whole `### ` subsection and everything under it,
                 including prose and numbered items that `remove` cannot reach)
- add_fact:    {"op": "add_fact", "subject": str, "predicate": str,
                "object": str, "valid_from": str | None}
                (apply_ops_with_db only)

Outcomes (kept on each entry of `applied`):
- "applied"        — the doc/DB changed
- "noop_dup"       — append: bullet already exists (case-insensitive);
                     replace: the new text already exists as a section bullet
                     (the matched one or another) — left unchanged;
                     add_fact: an exact or fuzzy duplicate already exists
- "noop_no_match"  — remove / replace: zero bullets matched

Reject reasons (kept on each entry of `rejected`):
- "unknown_op", "missing_field", "heading_missing", "heading_exists",
  "empty_line", "empty_lines", "empty_heading", "empty_match",
  "line_starts_with_hash", "heading_starts_with_hash", "multiple_matches",
  "subheading_missing",
  "empty_subject", "empty_predicate", "empty_object", "invalid_predicate",
  "invalid_valid_from", "object_too_long", "no_db_connection",
  "pinned_section", "pinned_heading", "heading_contains_newline",
  "line_contains_newline"

Heading names
-------------
An op's `heading` names a `## ` section compared stripped (`SectionedDoc.find_all`),
so a stray space neither misses an existing section nor lets `add_heading` write
a second one of the same name (ISSUE-1083). A file can still hold two sections
of one name, from before that or from a hand edit, and the ops then treat them
as one section: `remove`, `replace` and their duplicate checks reach every
bullet under the name, `append` dedups against all of them and lands in the
first (or in the first that has the named `### ` subsection), `remove_subheading`
takes the first matching subsection, and `remove_heading` drops every section
of the name. Nothing merges or rewrites the duplicates.

Pinned sections
---------------
A `## ` heading carrying `<!-- pinned -->` (`types.PINNED_MARKER`) is closed to
`remove`, `replace`, `remove_heading` and `remove_subheading` unless the caller
passes `allow_pinned=True`; such an op is rejected as `pinned_section`. The
same caller may not create one either: an `add_heading` carrying the marker is
rejected as `pinned_heading`. `append` to a pinned section is unaffected. Closed is the default, so the
nightly curator, which acts on nobody's request, is held off without passing
anything, and so is any automatic caller added later. The runtime `memory` CLI
acts on the user's own request and opts in. A hand edit never reaches this.
"""

from __future__ import annotations

import copy
import re
from typing import Any

from .types import (
    Section,
    SectionedDoc,
    classify_line,
    is_pinned_heading,
    normalize_bullet_text,
    subsection_bounds,
    subsection_is_empty,
    subsection_region_indices,
    top_region_indices,
)

# Matches actual heading-shaped tokens (`# `, `## `, ..., up to `###### `).
# Not a bare `#` followed by non-space (which is plausible content like a
# hashtag, footnote marker, or section reference).
_HEADING_SHAPED_RE = re.compile(r"^#{1,6}(\s|$)")

# Lowercase snake_case predicate names. Mirrors the validation the extraction
# prompt asks the LLM to follow; centralized here so runtime callers don't
# silently accept arbitrary predicates.
_PREDICATE_RE = re.compile(r"^[a-z][a-z0-9_]*$")

# YYYY-MM-DD without further calendar validation. The KG itself stores the
# string verbatim and does no date arithmetic on `valid_from`.
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_REQUIRED_FIELDS = {
    "append": ("heading", "line"),
    "add_heading": ("heading", "lines"),
    "remove": ("heading", "match"),
    "replace": ("heading", "match", "line"),
    "remove_heading": ("heading",),
    "remove_subheading": ("heading", "subheading"),
    "add_fact": ("subject", "predicate", "object"),
}

# The ops that take something out of a section or rewrite it in place: what a
# pinned section refuses to every caller but the user's own CLI.
_PINNED_REFUSED = frozenset(
    {"remove", "replace", "remove_heading", "remove_subheading"}
)

# Mirrors knowledge_graph.MAX_FACT_OBJECT_CHARS. Duplicated here to keep the
# ops module independent of the DB module on import.
_MAX_FACT_OBJECT_CHARS = 100


def apply_ops(
    doc: SectionedDoc,
    ops: list[dict[str, Any]],
    *,
    allow_pinned: bool = False,
) -> tuple[SectionedDoc, list[dict], list[dict]]:
    """Apply file-only ops. `add_fact` ops are routed to `rejected` as
    `no_db_connection` — use `apply_ops_with_db` if you need them.

    `allow_pinned` lets destructive ops reach a pinned section (module
    docstring, "Pinned sections")."""
    return _apply_ops_inner(doc, ops, db_ctx=None, allow_pinned=allow_pinned)


def apply_ops_with_db(
    doc: SectionedDoc,
    ops: list[dict[str, Any]],
    *,
    conn: Any,
    user_id: str,
    source_task_id: int | None = None,
    source_type: str = "extracted",
    allow_pinned: bool = False,
) -> tuple[SectionedDoc, list[dict], list[dict]]:
    """Apply ops including DB-aware ones (`add_fact`).

    The full op vocabulary is supported. `conn` must be a writable
    sqlite3 Connection; the caller is responsible for the surrounding
    transaction (this function does not commit).

    `source_type` is passed through to `knowledge_graph.add_fact` and
    determines the audit trail label on the resulting fact.
    """
    return _apply_ops_inner(
        doc,
        ops,
        db_ctx={
            "conn": conn,
            "user_id": user_id,
            "source_task_id": source_task_id,
            "source_type": source_type,
        },
        allow_pinned=allow_pinned,
    )


def _apply_ops_inner(
    doc: SectionedDoc,
    ops: list[dict[str, Any]],
    *,
    db_ctx: dict | None,
    allow_pinned: bool = False,
) -> tuple[SectionedDoc, list[dict], list[dict]]:
    new_doc = copy.deepcopy(doc)
    applied: list[dict] = []
    rejected: list[dict] = []

    for op in ops:
        kind = op.get("op")
        if kind not in _REQUIRED_FIELDS:
            rejected.append({"op": op, "reason": "unknown_op"})
            continue
        if not all(f in op for f in _REQUIRED_FIELDS[kind]):
            rejected.append({"op": op, "reason": "missing_field"})
            continue
        if (
            not allow_pinned
            and kind in _PINNED_REFUSED
            and _targets_pinned_section(new_doc, op)
        ):
            rejected.append({"op": op, "reason": "pinned_section"})
            continue

        result: tuple[str, dict] | str
        if kind == "append":
            result = _apply_append(new_doc, op)
        elif kind == "add_heading":
            result = _apply_add_heading(new_doc, op, allow_pinned=allow_pinned)
        elif kind == "remove":
            result = _apply_remove(new_doc, op)
        elif kind == "replace":
            result = _apply_replace(new_doc, op)
        elif kind == "remove_heading":
            result = _apply_remove_heading(new_doc, op)
        elif kind == "remove_subheading":
            result = _apply_remove_subheading(new_doc, op)
        else:  # "add_fact"
            result = _apply_add_fact(op, db_ctx)

        # Most appliers return a bare string; add_fact returns a
        # (outcome, extra) tuple so the fact_id can ride along.
        if isinstance(result, tuple):
            outcome_or_reason, extra = result
        else:
            outcome_or_reason, extra = result, None

        if outcome_or_reason in ("applied", "noop_dup", "noop_no_match"):
            entry: dict[str, Any] = {"op": op, "outcome": outcome_or_reason}
            if extra:
                entry.update(extra)
            applied.append(entry)
        else:
            rejected.append({"op": op, "reason": outcome_or_reason})

    return new_doc, applied, rejected


def _targets_pinned_section(doc: SectionedDoc, op: dict) -> bool:
    """Is the `## ` section this op names pinned?

    A missing heading is not pinned; the applier then answers
    `heading_missing` as it would for any other section.
    """
    heading = op.get("heading")
    if not isinstance(heading, str):
        return False
    return any(is_pinned_heading(s.heading) for s in doc.find_all(heading))


def normalize_to_bullet(text: str) -> str:
    """Strip an existing bullet marker if any and re-emit as `- {body}`."""
    body = normalize_bullet_text(text)
    return "- " + body


def validate_appendable_line(line: str) -> str | None:
    """Return None if line is OK, else a reject reason.

    Heading-like content (`#` runs followed by whitespace or EOL) is rejected
    because it would alter the section structure on the next parse. A bullet
    whose body merely contains `#` (hashtags, footnote markers, code-comment
    notes) is allowed — only `# `, `## `, ... shapes are blocked.

    An embedded newline is rejected for the same reason one op is one bullet
    everywhere else here. `_HEADING_SHAPED_RE` is not `MULTILINE`, so it only
    ever examined the first line, and `--line "note\\n### Injected"` therefore
    inserted a real subheading past a check whose whole job is to stop one.
    Worse than the heading itself is what follows: the injected lines are
    separate elements on the next parse, so the `remove` that undoes the
    append pops one of them and orphans the rest permanently, and every later
    append lands in a region the user did not choose. Both dedup paths and
    both `pop`/`replace` paths assume one line per bullet, so the contract is
    enforced rather than the symptom patched.
    """
    if not line or not line.strip():
        return "empty_line"
    if "\n" in line or "\r" in line:
        return "line_contains_newline"
    stripped = line.lstrip()
    body = normalize_bullet_text(line)
    if _HEADING_SHAPED_RE.match(body) or _HEADING_SHAPED_RE.match(stripped):
        return "line_starts_with_hash"
    return None


def _apply_append(doc: SectionedDoc, op: dict) -> str:
    sections = doc.find_all(op["heading"])
    if not sections:
        return "heading_missing"

    line = op["line"]
    reason = validate_appendable_line(line)
    if reason:
        return reason

    new_bullet = normalize_to_bullet(line)
    new_text_lower = normalize_bullet_text(new_bullet).lower()

    sub = op.get("subheading")
    if sub is not None and str(sub).strip():
        for candidate in sections:
            region = subsection_region_indices(candidate, str(sub))
            if region is not None:
                return insert_bullet_in_region(
                    candidate, region, new_bullet, new_text_lower
                )
        return "subheading_missing"

    # Dedup: any bullet in a top region of this name whose text matches?
    for candidate in sections:
        top_start, top_end = top_region_indices(candidate)
        for i in range(top_start, top_end):
            if classify_line(candidate.lines[i]) == "bullet":
                existing = normalize_bullet_text(candidate.lines[i]).lower()
                if existing == new_text_lower:
                    return "noop_dup"

    section = sections[0]
    start, end = top_region_indices(section)

    # Insertion position: after the last non-blank, non-subheading line in the
    # top region. If top region is empty/all-blank, insert at `start`.
    insert_at = start
    for i in range(start, end):
        cls = classify_line(section.lines[i])
        if cls != "blank" and cls != "subheading":
            insert_at = i + 1

    # If the line just before the insertion point is a paragraph, add a blank
    # gap so the new bullet doesn't visually fuse onto the paragraph. (Bullet
    # → bullet adjacency is the expected list shape, no gap needed.)
    if (
        insert_at > 0
        and classify_line(section.lines[insert_at - 1]) == "paragraph"
    ):
        section.lines.insert(insert_at, "")
        insert_at += 1

    # If the top region is entirely empty (e.g. just blank lines or empty),
    # insert_at remains at start — that's correct.
    section.lines.insert(insert_at, new_bullet)
    # Special case: section had NO top region (started immediately with a
    # `### subheading`). The new bullet now sits directly above that
    # subheading; add a blank line so it doesn't visually fuse onto the
    # heading. Other layouts (bullet → subheading) keep their tight
    # spacing — that's the established convention.
    if start == end:
        after = insert_at + 1
        if (
            after < len(section.lines)
            and classify_line(section.lines[after]) == "subheading"
        ):
            section.lines.insert(after, "")
    return "applied"


def _apply_add_heading(
    doc: SectionedDoc, op: dict, *, allow_pinned: bool = False
) -> str:
    heading = op["heading"]
    if not isinstance(heading, str) or not heading.strip():
        return "empty_heading"
    # One spelling for every check and for the stored section: the existence
    # check on the raw string let `"Preferences "` write a second
    # `## Preferences` (ISSUE-1083).
    heading = heading.strip()
    if heading.startswith("#"):
        return "heading_starts_with_hash"
    if "\n" in heading or "\r" in heading:
        return "heading_contains_newline"
    # A caller that may not prune a pinned section may not create one either,
    # or the curator could write a section it can never correct.
    if not allow_pinned and is_pinned_heading(heading):
        return "pinned_heading"
    if doc.find(heading) is not None:
        return "heading_exists"
    lines = op["lines"]
    if not isinstance(lines, list) or not lines:
        return "empty_lines"

    # Validate every line first; reject the whole op if any single line is bad.
    new_section_lines: list[str] = []
    for line in lines:
        if not isinstance(line, str):
            return "empty_lines"
        if not line.strip():
            # Drop blank inputs silently — they're not useful in a new section.
            continue
        # The same one-line, no-heading rule `append` applies: an embedded
        # newline here wrote a second `## ` heading into the file.
        reason = validate_appendable_line(line)
        if reason:
            return reason
        new_section_lines.append(normalize_to_bullet(line))

    if not new_section_lines:
        return "empty_lines"

    # Trailing blank for round-trip-friendly serialization.
    new_section_lines.append("")
    doc.sections.append(Section(heading=heading, lines=new_section_lines))
    return "applied"


def insert_bullet_in_region(
    section: Section, region: tuple[int, int], new_bullet: str, new_text_lower: str
) -> str:
    """Append `new_bullet` at the end of the `(start, end)` line region.

    Used for subheading-targeted appends. The region is a subsection's bullet
    range (no nested `### subheadings` inside it). Dedups against existing
    bullets in the region; inserts a blank gap when the preceding line is a
    paragraph so the bullet doesn't fuse onto it.
    """
    start, end = region
    for i in range(start, end):
        if classify_line(section.lines[i]) == "bullet":
            if normalize_bullet_text(section.lines[i]).lower() == new_text_lower:
                return "noop_dup"

    insert_at = start
    for i in range(start, end):
        if classify_line(section.lines[i]) != "blank":
            insert_at = i + 1

    if insert_at > 0 and classify_line(section.lines[insert_at - 1]) == "paragraph":
        section.lines.insert(insert_at, "")
        insert_at += 1

    section.lines.insert(insert_at, new_bullet)
    return "applied"


def find_unique_bullet(
    sections: list[Section], needle: str
) -> tuple[Section, int] | str:
    """Return the section and index of the single bullet containing `needle`.

    Searches every bullet line of every section given — the sections of one
    name (`SectionedDoc.find_all`), top regions AND subsections — so stale
    bullets anywhere under the name are reachable, and a hit in each of two
    same-named sections is as ambiguous as two in one. `### subheading`
    lines are never candidates (they classify as 'subheading', not 'bullet').
    Returns the reason string `"noop_no_match"` (zero) or `"multiple_matches"`
    (>1) when there isn't exactly one hit.
    """
    matches: list[tuple[Section, int]] = []
    for section in sections:
        for i, line in enumerate(section.lines):
            if classify_line(line) != "bullet":
                continue
            if needle in normalize_bullet_text(line).lower():
                matches.append((section, i))
    if len(matches) == 0:
        return "noop_no_match"
    if len(matches) > 1:
        return "multiple_matches"
    return matches[0]


def _apply_remove(doc: SectionedDoc, op: dict) -> str:
    sections = doc.find_all(op["heading"])
    if not sections:
        return "heading_missing"
    match = op["match"]
    if not match or not match.strip():
        return "empty_match"

    found = find_unique_bullet(sections, match.strip().lower())
    if isinstance(found, str):
        return found  # noop_no_match | multiple_matches

    section, index = found
    section.lines.pop(index)
    _drop_emptied_subsection(section, index)
    return "applied"


def _drop_emptied_subsection(section: Section, removed_at: int) -> None:
    """Take the `### ` heading with the last bullet that was under it.

    The same rule the CLI already applies one level up, where a `remove` that
    empties an overlay *file* deletes the file rather than leaving an empty one.
    A heading with nothing under it is the same defect at subsection scale: it
    survives, and rides into every prompt that loads the document, announcing a
    section that says nothing. Prose counts as content, so a subsection still
    holding a paragraph keeps its heading.

    `removed_at` is where the bullet was, which is inside the region if it had
    a heading at all — a bullet in the top region has none above it, and there
    is nothing to drop.
    """
    heading_idx = None
    for i in range(min(removed_at, len(section.lines)) - 1, -1, -1):
        if classify_line(section.lines[i]) == "subheading":
            heading_idx = i
            break
    if heading_idx is None:
        return  # top-region bullet: no subsection owns it

    end = len(section.lines)
    for j in range(heading_idx + 1, len(section.lines)):
        if classify_line(section.lines[j]) == "subheading":
            end = j
            break
    if subsection_is_empty(section, heading_idx + 1, end):
        del section.lines[heading_idx:end]


def _apply_remove_subheading(doc: SectionedDoc, op: dict) -> str:
    sections = doc.find_all(op["heading"])
    if not sections:
        return "heading_missing"
    for section in sections:
        bounds = subsection_bounds(section, str(op["subheading"]))
        if bounds is not None:
            start, end = bounds
            del section.lines[start:end]
            return "applied"
    return "subheading_missing"


def _apply_replace(doc: SectionedDoc, op: dict) -> str:
    sections = doc.find_all(op["heading"])
    if not sections:
        return "heading_missing"
    match = op["match"]
    if not match or not match.strip():
        return "empty_match"
    line = op["line"]
    reason = validate_appendable_line(line)
    if reason:
        return reason

    found_at = find_unique_bullet(sections, match.strip().lower())
    if isinstance(found_at, str):
        return found_at  # noop_no_match | multiple_matches

    section, found = found_at
    original = section.lines[found]
    # Preserve the matched bullet's indentation so a nested (subsection)
    # bullet keeps its depth after the rewrite.
    indent = original[: len(original) - len(original.lstrip())]
    new_line = indent + normalize_to_bullet(line)
    new_text_lower = normalize_bullet_text(new_line).lower()
    # Don't manufacture a duplicate: if the new text already exists as a bullet
    # anywhere under the name (the matched bullet itself, or another one), leave
    # the doc unchanged. This also covers the "no actual change" case.
    for candidate in sections:
        for existing in candidate.lines:
            if classify_line(existing) != "bullet":
                continue
            if normalize_bullet_text(existing).lower() == new_text_lower:
                return "noop_dup"
    section.lines[found] = new_line
    return "applied"


def _apply_remove_heading(doc: SectionedDoc, op: dict) -> str:
    sections = doc.find_all(op["heading"])
    if not sections:
        return "heading_missing"
    doc.sections = [s for s in doc.sections if not any(s is d for d in sections)]
    return "applied"


def _apply_add_fact(op: dict, db_ctx: dict | None) -> tuple[str, dict | None] | str:
    if db_ctx is None:
        return "no_db_connection"

    subject = op.get("subject", "")
    predicate = op.get("predicate", "")
    object_val = op.get("object", "")
    valid_from = op.get("valid_from")

    if not isinstance(subject, str) or not subject.strip():
        return "empty_subject"
    if not isinstance(predicate, str) or not predicate.strip():
        return "empty_predicate"
    if not isinstance(object_val, str) or not object_val.strip():
        return "empty_object"

    pred_norm = predicate.strip().lower()
    if not _PREDICATE_RE.match(pred_norm):
        return "invalid_predicate"

    if len(object_val.strip()) > _MAX_FACT_OBJECT_CHARS:
        return "object_too_long"

    if valid_from is not None:
        if not isinstance(valid_from, str) or not _ISO_DATE_RE.match(valid_from):
            return "invalid_valid_from"

    # Late import keeps this module loadable in tests that don't have a DB.
    from ..knowledge_graph import add_fact, ensure_table

    conn = db_ctx["conn"]
    ensure_table(conn)
    fact_id = add_fact(
        conn,
        db_ctx["user_id"],
        subject,
        pred_norm,
        object_val,
        valid_from=valid_from,
        source_task_id=db_ctx.get("source_task_id"),
        source_type=db_ctx.get("source_type", "extracted"),
    )
    if fact_id is None:
        # add_fact returns None on either exact-duplicate or fuzzy-skip;
        # both surface as `noop_dup` to the caller. The KG audit log
        # captures which.
        return ("noop_dup", None)
    return ("applied", {"fact_id": fact_id})
