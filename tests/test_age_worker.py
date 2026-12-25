"""The age worker: seal and open in a child, the passphrase down stdin.

The round trip is real age, so it costs scrypt derivations; the protocol
cases run a stand-in child that echoes what it was given.
"""

from __future__ import annotations

import io
import json
import sys

import pytest

from istota.maintenance import age_worker

PASSPHRASE = "ab" * 32

_ECHO = (
    "import json, os, sys; data = sys.stdin.buffer.read();"
    " sys.stdout.write(json.dumps({'env': sorted(os.environ), 'argv': sys.argv, 'stdin': data.decode()}))"
)


def test_a_sealed_file_opens_with_its_passphrase_and_no_other():
    sealed = age_worker.run_bytes(age_worker.SEAL, PASSPHRASE, b"the plaintext")

    assert sealed.startswith(b"age-encryption.org/v1\n-> scrypt ")
    assert age_worker.run_bytes(age_worker.OPEN, PASSPHRASE, sealed) == b"the plaintext"
    with pytest.raises(age_worker.AgeRefused):
        age_worker.run_bytes(age_worker.OPEN, "cd" * 32, sealed)


def test_input_that_is_not_age_is_refused():
    with pytest.raises(age_worker.AgeRefused):
        age_worker.run_bytes(age_worker.OPEN, PASSPHRASE, b"not age at all")


def test_the_passphrase_goes_down_stdin_and_the_child_gets_no_environment(monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "the master key")
    output = age_worker.run_bytes(
        age_worker.SEAL, PASSPHRASE, b"payload", command=[sys.executable, "-c", _ECHO])

    seen = json.loads(output)
    assert seen["stdin"] == PASSPHRASE + "\npayload"
    assert PASSPHRASE not in " ".join(seen["argv"])
    assert "ISTOTA_SECRET_KEY" not in seen["env"]
    assert set(seen["env"]) <= {"PATH", "LANG", "LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    assert PASSPHRASE not in " ".join(age_worker.default_command(age_worker.SEAL))


@pytest.mark.parametrize("script, error", [
    ("import os, signal; os.kill(os.getpid(), signal.SIGKILL)", "signal"),
    ("raise SystemExit(4)", "status 4"),
])
def test_a_child_that_dies_is_a_worker_error(script, error):
    with pytest.raises(age_worker.AgeWorkerError) as raised:
        age_worker.run_bytes(age_worker.OPEN, PASSPHRASE, b"x", command=[sys.executable, "-c", script])
    assert not isinstance(raised.value, age_worker.AgeRefused)
    assert error in str(raised.value)
    assert PASSPHRASE not in str(raised.value)


def test_a_failed_read_of_the_source_is_the_error_raised():
    class _Failing(io.RawIOBase):
        def readable(self):
            return True

        def readinto(self, buffer):
            raise OSError(5, "Input/output error")

    with pytest.raises(OSError) as raised:
        age_worker.run(
            age_worker.OPEN, PASSPHRASE, _Failing(), lambda out: out.read(),
            command=[sys.executable, "-c", _ECHO])
    assert raised.value.errno == 5
    assert not isinstance(raised.value, age_worker.AgeWorkerError)


def test_a_sink_that_fails_kills_the_child_and_its_error_is_raised():
    def _sink(out):
        raise ValueError("the sink gave up")

    with pytest.raises(ValueError, match="sink gave up"):
        age_worker.run(
            age_worker.SEAL, PASSPHRASE, io.BytesIO(b"x" * (4 * 1024 * 1024)), _sink,
            command=[sys.executable, "-c", "import sys, time; sys.stdin.buffer.read(); time.sleep(60)"])


@pytest.mark.parametrize("passphrase", ["", "two\nlines"])
def test_a_passphrase_that_is_not_one_line_is_refused_before_anything_runs(passphrase):
    with pytest.raises(ValueError):
        age_worker.run_bytes(age_worker.SEAL, passphrase, b"x", command=["/nonexistent"])


def _claiming_more_work(sealed: bytes) -> bytes:
    """The same file with a work factor no machine accepts in its header."""
    head, _, rest = sealed.partition(b"\n---")
    lines = head.split(b"\n")
    lines[1] = lines[1].rsplit(b" ", 1)[0] + b" 30"
    return b"\n".join(lines) + b"\n---" + rest


def test_a_file_too_costly_to_open_is_not_called_a_wrong_key(monkeypatch):
    monkeypatch.setattr(age_worker, "_COSTLY_WAIT_SECONDS", 0)
    sealed = _claiming_more_work(age_worker.run_bytes(age_worker.SEAL, "k", b"data"))
    assert age_worker._answer(age_worker.OPEN, "k", sealed) == (age_worker.EXIT_TOO_COSTLY, b"")


def test_an_open_refused_as_too_costly_is_tried_again(monkeypatch):
    import pyrage
    monkeypatch.setattr(age_worker, "_COSTLY_WAIT_SECONDS", 0)
    answers = [pyrage.DecryptError("Excessive work parameter for passphrase."), b"data"]

    def decrypt(data, passphrase):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(pyrage.passphrase, "decrypt", decrypt)
    assert age_worker._answer(age_worker.OPEN, "k", b"sealed") == (0, b"data")


def test_the_parent_names_a_busy_machine():
    command = [sys.executable, "-I", "-c", "import sys; sys.stdin.buffer.read(); sys.exit(5)"]
    with pytest.raises(age_worker.AgeTooCostly, match="too busy or too slow") as raised:
        age_worker.run_bytes(age_worker.OPEN, "k", b"data", command=command)
    assert not isinstance(raised.value, age_worker.AgeRefused)
