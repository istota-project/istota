"""Text for a person to approve, with the characters nothing draws spelled out."""

import unicodedata

_UNDRAWN_CATEGORIES = frozenset({"Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp"})
#: Unicode's Default_Ignorable_Code_Point ranges the categories above miss: a renderer
#: draws them as nothing, and a variation selector after each letter can carry a payload.
_UNDRAWN_RANGES = (
    (0x034F, 0x034F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F),
    (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFFA0, 0xFFA0), (0xE0100, 0xE01EF),
)


def visible_line(line: str) -> str:
    """A line with what a browser or a terminal would not draw spelled out, a line
    break included. A model reads a zero-width or tag character and the owner approving
    the text does not see it, and an escape sequence can redraw what a terminal shows."""
    return "".join(f"\\u{{{ord(char):04x}}}" if _undrawn(char) else char for char in line)


def _undrawn(char: str) -> bool:
    if char == "\t":
        return False
    if unicodedata.category(char) in _UNDRAWN_CATEGORIES:
        return True
    point = ord(char)
    return any(low <= point <= high for low, high in _UNDRAWN_RANGES)


def visible_text(text: str) -> str:
    """`visible_line` over text of several lines, keeping its line breaks."""
    return "\n".join(visible_line(line) for line in text.split("\n"))
