"""Runs in the shipped image: every decode operation, in its real namespace.

Prints one JSON object. `test_decode_worker_image.py` runs it as uid 10001 under
the stack's seccomp profile.
"""

import io
import json
import os
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from istota.config import Config
from istota.i18n import document_languages
from istota.sandbox import decode_child, decode_worker
from istota.sandbox.child_env import clean_env

# fonts-dejavu-core, which fontconfig brings. Pillow's own font has neither alphabet.
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"

# Letters English data does not have, in Latin script and in another one.
LETTERS = {
    "pl": "Zgłoś się na czczo między ósmą a dziewiątą",
    "uk": "Будь ласка, прийдіть натще до кабінету",
}

PROBE = """
import json, os, socket
def names(path):
    try:
        return sorted(os.listdir(path))
    except OSError:
        return None
def connects(address):
    try:
        socket.create_connection(address, 3).close(); return True
    except OSError:
        return False
print(json.dumps({
    "env": sorted(os.environ), "root": names("/"), "data": names("/data"), "proc": names("/proc"),
    "pid": os.getpid(), "network": connects(("1.1.1.1", 53)),
}))
"""


def main() -> None:
    os.environ["ISTOTA_SECRET_KEY"] = "a stack secret"
    Path("/data/istota.db").touch()
    config = Config()
    config.security.sandbox_enabled = True

    argv = decode_worker._command("render", 30, decode_worker.must_confine(config), clean_env())
    probe = subprocess.run(
        [*argv[: argv.index("-m")], "-c", PROBE], capture_output=True, text=True, timeout=60,
    )
    report = {
        "data_outside": os.listdir("/data"),
        "confined": Path(argv[0]).name == "bwrap",
        "probe": json.loads(probe.stdout) if probe.returncode == 0 else probe.stderr[-2000:],
    }

    picture = Image.new("RGB", (900, 120), "white")
    ImageDraw.Draw(picture).text(
        (30, 20), "Account 12345", fill="black", font=ImageFont.load_default(size=60),
    )
    png = io.BytesIO()
    picture.save(png, "PNG")

    requests = {
        "render": (png.getvalue(), {
            "max_pixels": 50_000_000, "max_edge": 300, "max_area": 1 << 20, "jpeg_quality": 85,
        }),
        "outbound": (png.getvalue(), {
            "max_pixels": 50_000_000, "max_edge": 300, "max_bytes": 1 << 20, "png": True,
            "jpeg_quality": 85,
        }),
        "avatar": (png.getvalue(), {
            "max_pixels": 50_000_000, "edge": 192, "formats": ["PNG"], "quality": 85, "method": 4,
        }),
        "resize": (png.getvalue(), {"size": [450, 60]}),
        "ocr": (png.getvalue(), {"words": True, "preprocess": False}),
        "clip": (_mp4(), {}),
    }
    assert set(requests) == set(decode_child.OPERATIONS)
    for op, (data, params) in requests.items():
        try:
            answer = decode_worker.decode(
                op, data, params, timeout=90, max_output=1 << 23, config=config,
            )
            report[op] = {"fields": answer.fields, "blobs": [len(blob) for blob in answer.blobs]}
        except decode_worker.DecodeError as exc:
            report[op] = {"error": exc.code, "name": exc.name}
    report["languages"] = {tag: _read_letter(tag, text, config) for tag, text in LETTERS.items()}
    listed = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=60)
    report["listed"] = listed.stdout.split("\n")[1:]
    print(json.dumps(report))


def _read_letter(tag: str, text: str, config: Config) -> dict:
    """What comes back for ``text``, read as English and in the resolver's languages."""
    font = ImageFont.truetype(FONT, 44)
    picture = Image.new("RGB", (int(font.getlength(text)) + 60, 140), "white")
    ImageDraw.Draw(picture).text((30, 40), text, fill="black", font=font)
    png = io.BytesIO()
    picture.save(png, "PNG")
    found = {"sent": text}
    chosen = document_languages.resolve(config, "", [tag])
    for name, codes in (("english", []), ("chosen", list(chosen.codes))):
        answer = decode_worker.decode(
            "ocr", png.getvalue(), {"words": True, "preprocess": False, "languages": codes},
            timeout=90, max_output=1 << 23, config=config,
        )
        found[name] = answer.fields["text"]
    return found


def _mp4() -> bytes:
    import av

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "gif.mp4"
        with av.open(str(path), "w") as container:
            stream = container.add_stream("mpeg4", rate=10)
            stream.width, stream.height, stream.pix_fmt = 64, 48, "yuv420p"
            for index in range(20):
                frame = av.VideoFrame.from_image(
                    Image.new("RGB", (64, 48), (index * 12, 0, 255 - index * 12)),
                )
                container.mux(stream.encode(frame))
            container.mux(stream.encode())
        return path.read_bytes()


if __name__ == "__main__":
    main()
