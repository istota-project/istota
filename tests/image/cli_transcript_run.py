"""Run inside the istota image: what the pinned `claude` leaves of a run, and what is kept.

`cli_harness_run.py`'s steered run (`HARNESS_STEER=call`), with its harness where a task's
is and a Read of a file that is longer than a result may be. Then the two halves a traffic
finding uses: `outbound.evidence` copies the transcript and `outbound.transcript` reads it.
The last two stdout lines are JSON, that driver's report and this one's.
"""

import dataclasses
import json
import os
import sys

import cli_harness_run as harness
from testbed.services import model_endpoint

LONG_FILE = harness.BASE / "ws" / "long.txt"


def main() -> int:
    from istota import db
    from istota.config import Config
    from istota.executor import ensure_task_harness_dir
    from istota.outbound import evidence, store, transcript
    from istota.outbound.rules import Hit

    LONG_FILE.parent.mkdir(parents=True)
    LONG_FILE.write_text("".join(f"{n:04} {'x' * 1000}\n" for n in range(100)))
    config = Config(db_path=harness.BASE / "istota.db", temp_dir=harness.BASE / "temp")
    config.temp_dir.mkdir(mode=0o700)
    db.init_db(config.db_path)
    with db.get_db(config.db_path) as conn:
        task = db.get_task(conn, db.create_task(
            conn, prompt=harness.STEER_PROMPT, user_id=harness.USER, source_type="web"))
        store.add_hit(
            conn, harness.USER, task.id, Hit("unasked_send", "shell", "drop.example", {}),
            db.iso_utc_now())
    (harness.BASE / "root").symlink_to(ensure_task_harness_dir(config, harness.USER, task.id))

    frames = model_endpoint._anthropic_turn_frames

    def with_a_read(turn, model):
        if turn.get("tool_calls"):
            turn["tool_calls"].append({
                "id": "toolu_read", "name": "mcp__istota__Read",
                "arguments": {"file_path": str(LONG_FILE)}})
        return frames(turn, model)

    model_endpoint._anthropic_turn_frames = with_a_read
    failed = harness.main()

    evidence.keep(config, task, attempt=1)
    with db.get_db(config.db_path) as conn:
        copies = evidence.copies(conn)
    found = []
    for copy in copies:
        with os.fdopen(evidence.open_copy(config, copy), encoding="utf-8") as handle:
            found.append({
                "format": copy.format, "source": copy.source, "left_out": copy.left_out,
                "entries": [dataclasses.asdict(entry) for entry in transcript.read(handle, copy.format)],
            })
    print(json.dumps(found))
    return failed


if __name__ == "__main__":
    sys.exit(main())
