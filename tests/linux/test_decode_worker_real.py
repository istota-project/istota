"""What the image decoder can reach, asked from inside its real namespace.

`tests/test_decode_worker.py` checks the command line. Here the same command
line runs with a probe in the decoder's place, and then with the decoder.
"""

import io
import json
import os
import shutil
import socket
import subprocess
import sys

import pytest
from PIL import Image, ImageDraw, ImageFont

from istota.config import Config
from istota.executor import _bwrap_available
from istota.sandbox import decode_child, decode_worker
from istota.sandbox.child_env import clean_env

from .test_sandbox_real import _unavailable

pytestmark = pytest.mark.linux

LIMITS = {"max_pixels": 50_000_000, "max_edge": 1568, "max_area": 1_150_000, "jpeg_quality": 85}

PROBE = """
import json, os, socket, sys
def reach(kind, address):
    s = socket.socket(kind, socket.SOCK_STREAM); s.settimeout(3)
    try:
        s.connect(address); return "connected"
    except OSError as exc:
        return type(exc).__name__
def readable(path):
    try:
        return bool(os.listdir(path)) if os.path.isdir(path) else bool(open(path, "rb").read(1))
    except OSError:
        return False
paths, port, abstract = json.loads(sys.argv[1])
print(json.dumps({
    "env": sorted(os.environ), "pid": os.getpid(), "root": sorted(os.listdir("/")),
    "seen": [p for p in paths if readable(p)],
    "tcp": reach(socket.AF_INET, ("127.0.0.1", port)),
    "unix": reach(socket.AF_UNIX, chr(0) + abstract),
    "interfaces": [name for _, name in socket.if_nameindex()],
    "writable": [p for p in sys.path if p and os.access(p, os.W_OK)],
}))
"""


@pytest.fixture(autouse=True)
def linux_only():
    if sys.platform != "linux":
        _unavailable("needs a real Linux kernel")
    if not _bwrap_available():
        _unavailable("needs a bubblewrap that can create namespaces")


@pytest.fixture
def config():
    config = Config()
    config.security.sandbox_enabled = True
    return config


def _png(size=(64, 48)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (1, 2, 3)).save(out, "PNG")
    return out.getvalue()


def test_a_config_with_the_sandbox_on_requires_the_namespace(config):
    assert decode_worker.must_confine(config) is True


def test_the_decoder_reaches_nothing(config, tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "stack-secret")
    secret = tmp_path / "istota.db"
    secret.write_text("rows")
    data = "/data" if os.path.isdir("/data") else str(tmp_path)
    abstract = f"decode-{os.getpid()}"
    env = clean_env()
    argv = decode_worker._command("render", 30, True, env)
    probe = [*argv[: argv.index("-m")], "-c", PROBE]
    paths = [data, str(tmp_path), str(secret), os.getcwd() + "/pyproject.toml", "/proc/1/environ",
             "/etc/passwd", os.path.expanduser("~")]
    with socket.create_server(("127.0.0.1", 0)) as tcp, socket.socket(socket.AF_UNIX) as unix:
        unix.bind("\0" + abstract)
        unix.listen(1)
        run = subprocess.run(
            [*probe, json.dumps([paths, tcp.getsockname()[1], abstract])],
            env={**os.environ}, capture_output=True, text=True, timeout=60,
        )
    assert run.returncode == 0, run.stderr
    seen = json.loads(run.stdout)

    # The parent handed its whole environment to bwrap; the child has only its own.
    assert set(seen["env"]) <= {"PATH", "LANG", "PWD", "LC_CTYPE"}
    assert seen["seen"] == []
    assert "data" not in seen["root"] and "proc" not in seen["root"]
    assert seen["tcp"] != "connected"
    assert seen["unix"] != "connected"
    # A new network namespace holds the kernel's own tunnel stubs beside `lo`.
    assert "eth0" not in seen["interfaces"]
    assert seen["pid"] < 10
    assert seen["writable"] == []


def test_it_decodes_in_there(config):
    answer = decode_worker.decode(
        "render", _png((3000, 200)), LIMITS, timeout=60, max_output=1 << 22, config=config,
    )
    assert answer.fields["vision_size"] == [1567, 104]
    decode_worker.image_blob(answer, 0, "image/png", (1567, 104))


def test_the_other_operations_work_in_there(config, monkeypatch):
    """Each with what it needs from the environment and under its own memory cap."""
    photo = io.BytesIO()
    Image.effect_noise((4000, 3000), 40).convert("RGB").save(photo, "JPEG")

    def run(op, **params):
        return decode_worker.decode(
            op, photo.getvalue(), params, timeout=90, max_output=1 << 24, config=config,
        )

    sent = run(
        "outbound", max_pixels=50_000_000, max_edge=2048, max_bytes=8 << 20, png=False,
        jpeg_quality=85,
    )
    decode_worker.image_blob(sent, 0, "image/jpeg", (2048, 1536))
    face = run(
        "avatar", edge=192, max_pixels=50_000_000, formats=["JPEG"], quality=85, method=4,
    )
    decode_worker.image_blob(face, 0, "image/webp", (192, 192))
    decode_worker.image_blob(run("resize", size=[400, 300]), 0, "image/jpeg", (400, 300))


def test_a_large_heic_photo_fits_the_memory_caps(config):
    """libheif decodes on threads, whose arenas count against the cap."""
    pillow_heif = pytest.importorskip("pillow_heif")
    for op, size, params in (
        ("render", (8000, 6000), LIMITS),
        ("avatar", (3200, 2400), {
            "edge": 192, "max_pixels": 8_000_000, "formats": ["HEIF"], "quality": 82, "method": 4,
        }),
    ):
        photo = io.BytesIO()
        noise = Image.effect_noise((size[0] // 8, size[1] // 8), 40).convert("RGB").resize(size)
        pillow_heif.from_pillow(noise).save(photo, quality=60)
        answer = decode_worker.decode(
            op, photo.getvalue(), params, timeout=90, max_output=1 << 24, config=config,
        )
        assert answer.blobs


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract is not installed")
def test_tesseract_runs_in_there(config, tmp_path):
    from istota.skills.transcribe.out_of_process import ocr_image_out_of_process

    picture = Image.new("RGB", (900, 120), "white")
    ImageDraw.Draw(picture).text(
        (30, 20), "Account 12345", fill="black", font=ImageFont.load_default(size=60),
    )
    picture.save(tmp_path / "shot.png")

    result = ocr_image_out_of_process(str(tmp_path / "shot.png"), config=config)
    assert result["text"] == "Account 12345", result


def test_the_largest_accepted_picture_fits_the_memory_cap(config):
    answer = decode_worker.decode(
        "render", _png((10_000, 5_000)), LIMITS, timeout=60, max_output=1 << 24, config=config,
    )
    assert answer.fields["size"] == [10_000, 5_000]


def test_memory_over_the_cap_is_an_answer(monkeypatch):
    """A decoder that asks for more than it may have ends its child, not the daemon."""
    script = (
        "from istota.sandbox import decode_child; import sys; "
        "decode_child._limit('render', 30); bytearray(3 << 30)"
    )
    run = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60,
    )
    assert run.returncode != 0
    assert "MemoryError" in run.stderr


def test_a_hang_is_killed_with_its_namespace(config, monkeypatch):
    real = decode_worker._command

    def sleeper(*args):
        argv = real(*args)
        return [*argv[: argv.index("-m")], "-c", "import time; time.sleep(600)"]

    monkeypatch.setattr(decode_worker, "_command", sleeper)
    with pytest.raises(decode_worker.DecodeError) as refused:
        decode_worker.decode("render", _png(), LIMITS, timeout=2, max_output=1 << 20, config=config)
    assert refused.value.code == "timeout"
    left = subprocess.run(["pgrep", "-f", "time.sleep(600)"], capture_output=True, text=True)
    assert left.stdout.split() == []


def test_the_operations_all_have_a_memory_cap():
    assert set(decode_child.MEMORY_BYTES) == set(decode_child.OPERATIONS)
