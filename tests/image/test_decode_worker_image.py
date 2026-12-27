"""The image decoder in the shipped image: does its namespace build there?

The daemon refuses to decode where it does not (`sandbox/decode_worker.py`), so
a missing grant or a missing bind would lose every picture a user sends.
"""

import json
from pathlib import Path

import pytest

from tests.support import tesseract_packs

from .conftest import assert_ok, run_in
from .test_cli_harness_init import _BWRAP_GRANT

pytestmark = pytest.mark.image

HERE = Path(__file__).resolve().parent


@pytest.fixture(scope="module")
def report(istota_image) -> dict:
    result = run_in(
        istota_image,
        ["-c", "set -eu; setpriv --reuid=10001 --regid=10001 --clear-groups -- "
               "python3 /harness/decode_worker_run.py"],
        volumes=[(HERE, "/harness", "ro")],
        docker_args=_BWRAP_GRANT,
    )
    return json.loads(assert_ok(result, "the decode driver").strip().splitlines()[-1])


def test_the_decoder_reaches_nothing(report):
    assert report["confined"] is True
    assert "istota.db" in report["data_outside"]
    probe = report["probe"]
    assert isinstance(probe, dict), probe
    assert set(probe["env"]) <= {"PATH", "LANG", "PWD", "LC_CTYPE"}
    assert probe["data"] is None and probe["proc"] is None
    assert probe["network"] is False
    assert probe["pid"] < 10


@pytest.mark.parametrize("op", ["render", "outbound", "avatar", "resize", "clip"])
def test_each_operation_answers_a_picture(report, op):
    assert report[op].get("blobs"), report[op]


def test_tesseract_reads_in_there(report):
    assert report["ocr"]["fields"]["text"] == "Account 12345"


@pytest.mark.parametrize("tag", ["pl", "uk"])
def test_a_letter_keeps_its_letters_in_its_own_language(report, tag):
    letter = report["languages"][tag]
    assert letter["chosen"] == letter["sent"]
    assert letter["english"] != letter["sent"]


def test_every_debian_language_is_there_and_no_script_data(report):
    listed = {line.strip() for line in report["listed"]} - {""}
    # Debian may add one; the recorded ones have to stay.
    assert set(tesseract_packs.CODES) <= listed
    assert not {code for code in listed if "/" in code}
