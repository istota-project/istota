"""This process as a skill command of a running task, for a command that shares.

The task, the checkpoint, its socket and the database are real. What the command would
send over the network is the test's to replace.

And for what a person releases later, `released` and `refuse_released`.
"""

from __future__ import annotations

import itertools
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from istota import db
from istota.outbound import checkpoint as outbound_checkpoint
from istota.outbound import client, recipients
from istota.outbound.checkpoint import Checkpoint


class ShareAttempt:
    def __init__(self, config, checkpoint: Checkpoint):
        self.config = config
        self.checkpoint = checkpoint

    def refuse(self) -> None:
        """Refuse every recipient from now on."""
        self.checkpoint.policy = lambda _out, _facts: client.Verdict(False, "not_today")

    def lose_the_socket(self) -> None:
        self.checkpoint._server.stop()

    def rows(self) -> dict[str, tuple]:
        """Ends the attempt: who was shared with, as ``(count, refusals, named_by)``."""
        self.checkpoint.close()
        with db.get_db(self.config.db_path) as conn:
            return {
                row["destination"]: (row["count"], row["refusals"], row["named_by"])
                for row in conn.execute("SELECT * FROM task_traffic WHERE path = 'share'")}


@contextmanager
def share_attempt(config, monkeypatch, prompt: str = "go on") -> Iterator[ShareAttempt]:
    """An attempt at a task of alice's that said ``prompt``."""
    db.init_db(config.db_path)
    with db.get_db(config.db_path) as conn:
        task = db.get_task(conn, db.create_task(conn, prompt=prompt, user_id="alice", source_type="web"))
    path = Path(tempfile.gettempdir()) / f"istota-test-attempt-{os.getpid()}.sock"
    checkpoint = Checkpoint(config, task, socket_path=path)
    checkpoint.start()
    monkeypatch.setattr(client, "_process_client", client.Client(str(path)))
    monkeypatch.setattr(client, "_failures", itertools.count())
    monkeypatch.setattr(recipients, "_was_refused", False)
    try:
        yield ShareAttempt(config, checkpoint)
    finally:
        checkpoint.close()


def released(config) -> list[tuple]:
    """Every share recorded, as ``(task_id, destination, count, refusals, named_by)``."""
    with db.get_db(config.db_path) as conn:
        return [
            (row["task_id"], row["destination"], row["count"], row["refusals"], row["named_by"])
            for row in conn.execute("SELECT * FROM task_traffic WHERE path = 'share' ORDER BY id")]


def refuse_released(monkeypatch) -> None:
    """Refuse whatever is asked about after its task has ended."""
    make = outbound_checkpoint.for_finished_task

    def refusing(*args, **kwargs):
        late = make(*args, **kwargs)
        if late is not None:
            late.policy = lambda _out, _facts: client.Verdict(False, "not_today")
        return late
    monkeypatch.setattr(outbound_checkpoint, "for_finished_task", refusing)
