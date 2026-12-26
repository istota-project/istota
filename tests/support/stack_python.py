"""Python run inside a service of a testbed stack, for the smoke tier's web half."""

from __future__ import annotations

import textwrap

CONTAINER_CONFIG = "/data/config/config.toml"
WEB_SERVICE = "web"
_DROP = "istota-drop"


def run_python(stack, service: str, code: str, *, timeout: int = 60) -> str:
    """Run ``code`` with the image's interpreter in ``service``, as the uid the
    service itself runs as."""
    argv = ["uv", "run", "python", "-c", textwrap.dedent(code)]
    if service == WEB_SERVICE:
        # `Stack.exec` drops only for the daemon; the web process runs as the
        # same uid, and a root-owned staging directory would lock the daemon out.
        argv = [_DROP, *argv]
    result = stack.exec(argv, service=service, timeout=timeout)
    assert result.returncode == 0, (
        f"python in {service} exited {result.returncode}\n"
        f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
    )
    return result.stdout


def marked(output: str, marker: str) -> str:
    """What follows ``marker`` on the line that starts with it."""
    for line in output.splitlines():
        if line.startswith(marker + " "):
            return line[len(marker) + 1:]
    raise AssertionError(f"no {marker} line in:\n{output}")
