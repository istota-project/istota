"""Python run inside a service of a testbed stack, for the smoke tier's web half."""

from __future__ import annotations

import json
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


def answer_as(
    stack, routes: str, user: str, method: str, path: str, body: dict | None = None,
) -> tuple[int, dict]:
    """What the web process's own route answers ``user``, by the module of
    `istota.webui` that has it. The lean stack signs nobody in, so the user is put in;
    `require_admin` is the real one."""
    printed = run_python(stack, WEB_SERVICE, f"""
        import json
        from pathlib import Path
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from istota.config import load_config
        from istota.webui import {routes}
        from istota.webui.router_stubs import require_auth, verify_origin
        app = FastAPI()
        app.state.istota_config = load_config(Path({CONTAINER_CONFIG!r}))
        app.include_router({routes}.router)
        app.dependency_overrides[require_auth] = lambda: {{"username": {user!r}}}
        app.dependency_overrides[verify_origin] = lambda: None
        answer = TestClient(app).request({method!r}, {path!r}, json={body!r})
        print("ANSWER", answer.status_code, json.dumps(answer.json()))
    """, timeout=90)
    status, _, answer = marked(printed, "ANSWER").partition(" ")
    return int(status), json.loads(answer)
