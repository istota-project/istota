"""A profile picture, handed from the web container to the daemon.

ISSUE-1506 moved the decode out of the web process, because the web container
cannot build the decoder's namespace. The default suite runs both halves in one
process with no bwrap, so it can witness neither that the upload crosses
through the shared ``/data`` volume, nor that the web container refuses to
decode.

The web half runs as the call the route makes, inside the web container, for
the reason ``test_health_extract_in_stack.py`` gives.
"""

from __future__ import annotations

import json

import pytest

from ..support.stack_python import CONTAINER_CONFIG, WEB_SERVICE, marked, run_python

pytestmark = [pytest.mark.smoke, pytest.mark.profile("browser")]

USER = "testuser"

PICTURE = f"""
    import io, json
    from pathlib import Path
    from PIL import Image
    from istota.config import load_config
    config = load_config(Path({CONTAINER_CONFIG!r}))
    out = io.BytesIO()
    Image.new("RGB", (320, 200), (200, 40, 40)).save(out, "PNG")
    png = out.getvalue()
"""


def test_an_upload_left_by_web_is_stored_by_the_daemon(stack):
    answer = json.loads(marked(run_python(stack, WEB_SERVICE, PICTURE + f"""
    import asyncio
    from istota.webui import avatar_requests
    from istota.webui.avatars import AvatarError
    try:
        stored = asyncio.run(avatar_requests.store_upload(
            config, {USER!r}, avatar_requests.USER, png, "image/png",
        ))
    except AvatarError as exc:
        stored = {{"status": exc.status, "error": exc.message}}
    staging = config.temp_dir / ".avatar-upload"
    print("STORED", json.dumps({{
        **stored, "staging_made": staging.is_dir(),
        "left": sorted(p.name for p in staging.glob("*")),
    }}))
    """), "STORED"))

    assert len(answer.get("hash", "")) == 64, f"{answer}\n--- daemon logs ---\n{stack.logs()}"
    assert answer["staging_made"] is True
    assert answer["left"] == [], "the staged upload outlived its answer"

    row = json.loads(marked(run_python(stack, "daemon", f"""
        import hashlib, json
        from pathlib import Path
        from istota import db
        from istota.config import load_config
        from istota.webui import avatars
        config = load_config(Path({CONTAINER_CONFIG!r}))
        with db.get_db(config.db_path) as conn:
            row = avatars.get_user_avatar(conn, {USER!r})
        print("ROW", json.dumps(row and {{
            "hash": row.content_hash, "source": row.source, "bytes": len(row.image),
            "digest": hashlib.sha256(row.image).hexdigest(),
            "webp": row.image[8:12] == b"WEBP",
        }}))
    """), "ROW"))
    assert row == {
        "hash": answer["hash"], "digest": answer["hash"], "source": "upload",
        "bytes": answer["bytes"], "webp": True,
    }


DECODE = PICTURE + """
    from istota.sandbox import decode_worker
    try:
        answer = decode_worker.decode(
            "resize", png, {"size": [32, 20]}, timeout=30, max_output=1 << 20, config=config,
        )
        outcome = f"{len(answer.blobs)} picture"
    except decode_worker.DecodeError as exc:
        outcome = exc.code
    print("DECODE", outcome)
"""


@pytest.mark.parametrize("service, outcome", [
    # The premise of the hand-over. If the web container is ever given the
    # sandbox grant this goes red, and the hand-over can be revisited.
    (WEB_SERVICE, "unconfined"),
    # The control: the same call where the namespace can be built.
    ("daemon", "1 picture"),
])
def test_only_the_daemon_decodes(stack, service, outcome):
    assert marked(run_python(stack, service, DECODE), "DECODE") == outcome
