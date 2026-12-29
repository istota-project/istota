"""One text cut to a length by dropping its middle, with a note where it was.

Head *and* tail, because the end is often the part that matters: a build log's
error, or the link of a confirmation mail.
"""

from __future__ import annotations


def head_and_tail(text: str, limit: int) -> tuple[str, bool, int]:
    """``(text, truncated, chars_total)``, ``text`` at most ``limit`` characters.

    ``limit`` bounds the *result*, note included, rather than the two halves.
    Charging the note to the caller instead let the "cap" make the text longer
    than the input: at ``limit=1`` a two-character string came back with every
    original character plus twenty-five injected ones, flagged ``truncated``
    and reporting ``[truncated 0 chars]``. Below the width where a head, a tail
    and the note between them all fit, there is no head-and-tail to write and
    the text is clipped instead: a degenerate setting, kept honest rather than
    made to work. A ``limit`` of 0 or less is no limit.
    """
    total = len(text)
    if limit <= 0 or total <= limit:
        return text, False, total
    # `total` is the widest the count can print, so this bounds the real note.
    widest_note = len(f"\n… [truncated {total} chars] …\n")
    if limit <= 2 * widest_note:
        return text[:limit], True, total
    half = (limit - widest_note) // 2
    dropped = total - 2 * half
    note = f"\n… [truncated {dropped} chars] …\n"
    return text[:half] + note + text[-half:], True, total
