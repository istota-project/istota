"""The recipes of a skill body: its fenced blocks, for a test that checks or runs one."""

from __future__ import annotations


def fenced_blocks(body: str):
    """Each ``` block, as its own string. The one parser of a skill body's recipes.

    Toggling on `line.startswith` misses an indented fence, which is the normal
    way to put a recipe inside a list item; `developer` has two, in the Error
    Handling bullets. Miss those and every following line is classified
    inversely, so a guard that only inspects runnable lines silently starts
    inspecting prose instead.

    The toggle assumes fences nest nowhere and come in pairs — true of this
    document, and it would break on a heredoc that printed three backticks.
    Kept in one place so that assumption has one home rather than three.
    """
    current, in_fence = [], False
    for line in body.splitlines():
        if line.lstrip().startswith("```"):
            if in_fence:
                yield "\n".join(current)
                current = []
            in_fence = not in_fence
            continue
        if in_fence:
            current.append(line)


def fenced_block(body: str, marker: str) -> str:
    """The whole ``` block containing `marker`.

    `test_developer_workflow_skills._extract` takes a start line and a stop
    line, which needs a stop token appearing nowhere earlier in the block. The GitLab recipe has none worth
    relying on — `fi` is a substring of `confirm`, `exit 1` occurs twice — so
    the fence is the safer unit to lift.
    """
    hits = [b for b in fenced_blocks(body) if marker in b]
    assert len(hits) == 1, (
        f"expected exactly one fenced block containing {marker!r}, got {len(hits)}"
    )
    return hits[0]
