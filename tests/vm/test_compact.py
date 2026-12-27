"""`istota-stack compact` on a real VM: the stack stops, the file shrinks, the
stack comes back.

The database gets 6,000 rows of 4 KB in the memory index and loses all but one
of them again, which leaves the file with more than 16 MiB of free pages. The
report must stop nothing. `--apply` must stop the daemon and the web process,
shrink the file, keep the row that is left findable, and bring the stack back
healthy. Its container is the daemon's service run once: a read-only root, /tmp
in memory, and uid 10001 on the state directory, which only a real run shows to
be enough for `VACUUM`. A signal while that container runs must remove it and
start the stack.

Control `compact-leaves-the-stack-up`: `istota-stack` without the stop, so the
verb runs beside the live daemon and web process.
"""

from __future__ import annotations

import json
import shlex

import pytest

from . import lima

pytestmark = pytest.mark.vm

CONTROLS = ("compact-leaves-the-stack-up",)
CONTAINER = "istota-memory-compact"
DB = "/data/db/istota.db"
USER = "vmtier-compact"
KEPT = "vmtierkeptrow"
MIB = 1024 * 1024

SEED = f"""
import hashlib, sqlite3
conn = sqlite3.connect({DB!r}, timeout=60)
with conn:
    conn.execute("DELETE FROM memory_chunks WHERE user_id = {USER!r}")
    for i in range(6000):
        text = ("{KEPT} " if i == 0 else "") + f"row {{i}} " + "some filler text " * 240
        conn.execute(
            "INSERT INTO memory_chunks (user_id, source_type, source_id, chunk_index, content, content_hash) "
            "VALUES (?, 'conversation', ?, 0, ?, ?)",
            ({USER!r}, f"vmtier-{{i}}", text, hashlib.sha256(text.encode()).hexdigest()))
with conn:
    conn.execute("DELETE FROM memory_chunks WHERE user_id = {USER!r} AND source_id != 'vmtier-0'")
"""

SIZES = f"""
import json, os, sqlite3
conn = sqlite3.connect({DB!r}, timeout=60)
one = lambda sql: conn.execute(sql).fetchone()[0]
page = one("PRAGMA page_size")
print(json.dumps({{
    "logical": one("PRAGMA page_count") * page,
    "free": one("PRAGMA freelist_count") * page,
    "file": os.stat({DB!r}).st_size,
    "owner": os.stat({DB!r}).st_uid,
    "check": one("PRAGMA quick_check"),
    "kept": one("SELECT COUNT(*) FROM memory_chunks_fts WHERE memory_chunks_fts MATCH '{KEPT}'"),
}}))
"""


def _python(vm: lima.Vm, code: str) -> str:
    return lima.stack_exec(vm, f"python3 -c {shlex.quote(code)}").stdout.strip()


def _sizes(vm: lima.Vm) -> dict:
    return json.loads(_python(vm, SIZES).splitlines()[-1])


def _started(vm: lima.Vm) -> dict[str, str]:
    """When each writer's container last started; empty for one that is not running."""
    found = {}
    for service in ("daemon", "web"):
        cid = lima.container(vm, service)
        found[service] = vm.out(f"docker inspect -f '{{{{.State.StartedAt}}}}' {cid}") if cid else ""
    return found


def _wait_answers(vm: lima.Vm) -> None:
    lima.wait_healthy(vm)
    lima.wait_for(lambda: vm.ok("curl -sf -m 10 -o /dev/null http://127.0.0.1:8080/istota/"),
                  timeout=300, what="the web UI behind nginx")


@pytest.fixture(scope="module")
def stack(local_stack):
    lima.wait_healthy(local_stack)
    try:
        yield local_stack
    finally:
        _wait_answers(local_stack)
        _python(local_stack, f"""
import sqlite3
conn = sqlite3.connect({DB!r}, timeout=60)
with conn:
    conn.execute("DELETE FROM memory_chunks WHERE user_id = {USER!r}")
""")


@pytest.fixture(scope="module")
def compacted(stack) -> dict:
    """The sizes, start times and output around one report and one --apply."""
    control = lima.control() if lima.control() in CONTROLS else ""
    command = lima.stack_command(stack, control)
    _python(stack, SEED)
    before, started = _sizes(stack), _started(stack)
    report = stack.run("istota-stack compact < /dev/null", check=False)
    after_report = _started(stack)
    applied = stack.run(f"{command} compact --apply < /dev/null", check=False, timeout=1800)
    _wait_answers(stack)
    return {
        "before": before, "started": started, "report": report, "after_report": after_report,
        "applied": applied, "after": _sizes(stack), "restarted": _started(stack),
    }


class TestCompact:
    def test_the_report_stops_nothing(self, compacted):
        report = compacted["report"]
        assert report.returncode == 0, report.stdout + report.stderr
        assert "nothing was written" in report.stdout
        assert compacted["after_report"] == compacted["started"]
        assert all(compacted["started"].values()), compacted["started"]

    def test_the_stack_was_stopped_and_is_back(self, compacted):
        for service, started in compacted["restarted"].items():
            assert started and started != compacted["started"][service], (service, compacted["applied"].stdout)

    def test_the_file_shrank_and_kept_its_rows(self, compacted):
        applied, before, after = compacted["applied"], compacted["before"], compacted["after"]
        assert applied.returncode == 0, applied.stdout[-3000:] + applied.stderr[-3000:]
        assert before["free"] > 16 * MIB, before
        assert after["file"] < before["logical"] - 16 * MIB, (before, after)
        assert after["check"] == "ok" and before["kept"] == after["kept"] == 1, (before, after)
        assert after["owner"] == 10001

    def test_nothing_is_left_behind(self, stack, compacted):
        assert stack.out(f"docker ps -aq --filter name=^{CONTAINER}$") == ""
        assert not stack.ok(f"test -e {lima.STACK}/data/db/.compact-tmp")

    def test_a_signal_removes_the_container_and_starts_the_stack(self, stack, compacted):
        before = _started(stack)
        result = stack.run(f"""
istota-stack compact --apply < /dev/null > {lima.SCRATCH}/compact.log 2>&1 &
pid=$!
tries=0
until [ -n "$(docker ps -q --filter name=^{CONTAINER}$)" ]; do
    tries=$((tries + 1))
    if [ "$tries" -gt 1200 ]; then cat {lima.SCRATCH}/compact.log; exit 99; fi
    sleep 0.05
done
kill -TERM "$pid"
rc=0
wait "$pid" || rc=$?
cat {lima.SCRATCH}/compact.log
rm -f {lima.SCRATCH}/compact.log
exit "$rc"
""", check=False, timeout=1200)
        assert result.returncode == 143, result.stdout[-3000:] + result.stderr[-3000:]
        assert "compact was interrupted" in result.stdout
        assert stack.out(f"docker ps -aq --filter name=^{CONTAINER}$") == ""
        _wait_answers(stack)
        after = _started(stack)
        assert all(after[service] != before[service] for service in before), (before, after)
        sizes = _sizes(stack)
        assert sizes["check"] == "ok" and sizes["kept"] == 1, sizes
