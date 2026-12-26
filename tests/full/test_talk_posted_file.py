"""Which file a Talk message names, against the tier's real Nextcloud.

What only a real server can say: the `file` parameter the bot reads for a file
Nextcloud puts in the bot's flat `Talk/` folder, and for one the bot owns, which
stays where it is while `Talk/` can hold another conversation's file of the same
name; and that a SEARCH by the message's file id answers with the bot's path.

The message goes through `extract_attachments` and `download_talk_attachments`
in this process, on a local workspace, and through the daemon, whose workspace
is a mount of one Nextcloud folder.
"""

from __future__ import annotations

import re
import secrets
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from istota.config import Config, NextcloudConfig
from istota.scheduler import download_talk_attachments
from istota.transport.talk.inbound import extract_attachments

pytestmark = [pytest.mark.full, pytest.mark.profile("full")]

STORAGE = "Shared Files"
SCRIPT = [{"text": "read it"}] * 8


@pytest.fixture
def other_user(stack):
    """A second Nextcloud account, removed afterwards."""
    nextcloud = stack.service("nextcloud")
    nextcloud.users()  # The service retries reads while the front door comes up.
    user = f"posted-{uuid.uuid4().hex[:8]}"
    nextcloud._passwords[user] = secrets.token_urlsafe(24)
    nextcloud._ocs("/ocs/v2.php/cloud/users", method="POST",
                   body={"userid": user, "password": nextcloud._passwords[user]})
    try:
        yield user
    finally:
        # Before the account goes: the service's reset signs in as the owner.
        for room in [r for r in nextcloud._created_rooms if r[1] == user]:
            nextcloud._ocs(f"/ocs/v2.php/apps/spreed/api/v4/room/{room[0]}",
                           user=user, method="DELETE")
            nextcloud._created_rooms.remove(room)
        nextcloud._ocs(f"/ocs/v2.php/cloud/users/{user}", method="DELETE")


def _put(nextcloud, user: str, path: str, body: bytes) -> None:
    parts = path.split("/")[:-1]
    for depth in range(1, len(parts) + 1):
        _, status = nextcloud._dav("/".join(parts[:depth]), user=user, method="MKCOL")
        assert status in (201, 405), (path, status)
    _, status = nextcloud._dav(path, user=user, method="PUT", body=body)
    assert status in (201, 204), (path, status)


def _share(nextcloud, user: str, path: str, **body) -> dict:
    answer = nextcloud._ocs(
        "/ocs/v2.php/apps/files_sharing/api/v1/shares", user=user, method="POST",
        body={"path": path, **body},
    )
    assert answer.status_code in (100, 200), answer
    return answer.data


def _post(nextcloud, token: str, user: str, path: str) -> dict:
    """Post a file of the user's into the room; the message as the bot reads it."""
    _share(nextcloud, user, path, shareType=10, shareWith=token)
    return next(
        row for row in nextcloud.messages(token, user=nextcloud.bot_user)
        if (row.get("messageParameters") or {}).get("file")
    )


def _room(nextcloud, owner: str) -> str:
    return nextcloud.create_room(
        name=f"testbed-{uuid.uuid4().hex[:8]}", participants=[nextcloud.bot_user], actor=owner,
    )


def _post_three(nextcloud, other: str, name: str) -> tuple[str, dict, str, dict, str]:
    """The other user's file, then two of the test user's under the same name:
    one the bot owns, in the test user's workspace folder, and one of their own."""
    user, bot = nextcloud.test_user, nextcloud.bot_user
    _put(nextcloud, other, f"docs/{name}", b"the other user's")
    decoy = _post(nextcloud, _room(nextcloud, other), other, f"/docs/{name}")
    assert decoy["messageParameters"]["file"]["path"] == f"Talk/{name}", decoy

    folder = f"posted-{uuid.uuid4().hex[:8]}"
    held = f"Users/{user}/{folder}/{name}"
    _put(nextcloud, bot, f"{STORAGE}/{held}", b"from the workspace")
    shared = _share(nextcloud, bot, f"/{STORAGE}/Users/{user}/{folder}",
                    shareType=0, shareWith=user, permissions=31)
    from_workspace_room = _room(nextcloud, user)
    from_workspace = _post(
        nextcloud, from_workspace_room, user, f"{shared['file_target']}/{name}",
    )
    posted = from_workspace["messageParameters"]["file"]
    # The bare name, which is also the name of the other user's file.
    assert (posted["name"], posted["path"]) == (name, f"{STORAGE}/{held}"), posted

    _put(nextcloud, user, f"{folder}-own/{name}", b"the user's own")
    own_room = _room(nextcloud, user)
    own = _post(nextcloud, own_room, user, f"/{folder}-own/{name}")
    posted = own["messageParameters"]["file"]
    assert posted["path"] == f"Talk/{posted['name']}" != f"Talk/{name}", posted
    return from_workspace_room, from_workspace, own_room, own, held


def test_a_local_workspace_fetches_the_file_that_was_posted(stack, other_user, tmp_path):
    nextcloud = stack.service("nextcloud")
    name = f"scan-{uuid.uuid4().hex[:8]}.txt"
    _, from_workspace, _, own, _ = _post_three(nextcloud, other_user, name)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = Config(
        workspace_path=workspace, temp_dir=tmp_path / "temp",
        nextcloud=NextcloudConfig(
            url=nextcloud.base_url, username=nextcloud.bot_user,
            app_password=nextcloud._passwords[nextcloud.bot_user], dav_prefix=STORAGE,
        ),
    )

    def read(message: dict, user_id: str) -> str:
        task = SimpleNamespace(
            id=0, user_id=user_id, conversation_token=f"r{message['id']}{user_id[:3]}",
            talk_message_id=int(message["id"]),
        )
        [path] = download_talk_attachments(config, task, extract_attachments(message))
        return Path(path).read_text() if path.startswith("/") else path

    assert read(from_workspace, nextcloud.test_user) == "from the workspace"
    assert read(own, nextcloud.test_user) == "the user's own"
    # Another user's workspace folder is not opened, and nothing stands in for it.
    assert read(from_workspace, other_user) == f"Talk/{name}"


@pytest.mark.script(SCRIPT)
def test_the_daemon_reads_the_file_that_was_posted(stack, other_user):
    nextcloud = stack.service("nextcloud")
    name = f"scan-{uuid.uuid4().hex[:8]}.txt"
    first, _, second, _, held = _post_three(nextcloud, other_user, name)

    for token in (first, second):
        task = stack.probe.wait_for_task(status="completed", talk_token=token, timeout=240)
        assert task["status"] == "completed", stack.diagnostics(task)

    stem = re.escape(name.removesuffix(".txt"))
    named = set(re.findall(
        rf"(/\S*/{stem}(?: \(\d+\))?\.txt) \[local path\]",
        stack.endpoint.transcript(),
    ))
    assert f"/mnt/shared/{held}" in named, named
    contents = set()
    for path in named:
        # The room's fetched copy outlives the task's own; read it by its name.
        found = stack.exec(["find", "/mnt/shared", "-name", Path(path).name, "-type", "f",
                            "-exec", "cat", "{}", ";"])
        contents.add(found.stdout)
    assert contents == {"from the workspace", "the user's own"}, (named, contents)
