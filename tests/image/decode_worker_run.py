"""Runs in the shipped image: every decode operation, in its real namespace.

Prints one JSON object. `test_decode_worker_image.py` runs it as uid 10001 under
the stack's seccomp profile.
"""

import io
import json
import os
import random
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from istota import image_attachments, user_profiles
from istota.config import Config
from istota.db import init_db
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

PRINTED = """please bring the printed letter with you when coming on Friday morning because
reception cannot find an appointment without one and parking behind the building is
closed until further notice""".split()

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
    heading, *report["listed"] = listed.stdout.split("\n")
    report["most"] = _read_a_photo_in_the_most(Path(re.search('"(.+)"', heading)[1]), config)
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


def _read_a_photo_in_the_most(data: Path, config: Config) -> dict:
    """A 12-megapixel page read in the three largest languages here, and English.

    Once at its full size, as `transcribe ocr` reads it, and once through the
    attachment pass for a user who chose them.
    """
    english = document_languages.installed().code("en")
    tags = {code: tag for tag, code in document_languages.installed().by_tag.items() if code != english}
    largest = sorted(tags, key=lambda code: (data / f"{code}.traineddata").stat().st_size)[-3:]
    config.db_path = Path("/data/languages.db")
    config.temp_dir = Path("/tmp")
    init_db(config.db_path)
    user_profiles.ensure_profile(config.db_path, "alice")
    user_profiles.update_profile(
        config.db_path, "alice", document_languages=[tags[code] for code in largest],
    )
    chosen = document_languages.resolve(config, "alice")
    photo, sent = _photo()
    found = {
        "sent": sent, "codes": list(chosen.codes), "limit": decode_child.MEMORY_BYTES["ocr"],
        "data_bytes": sum((data / f"{code}.traineddata").stat().st_size for code in chosen.codes),
        "time_limit": image_attachments.OCR_TOTAL_TIMEOUT_SECONDS,
    }

    def full_size() -> str:
        answer = decode_worker.decode(
            "ocr", photo, {"words": True, "preprocess": False, "languages": list(chosen.codes)},
            timeout=found["time_limit"], max_output=1 << 23, config=config,
        )
        return answer.fields["text"]

    def attached() -> str:
        source = Path("/data/photo.jpg")
        source.write_bytes(photo)
        read = image_attachments.prepare_image_attachments(
            [str(source)], Path("/data/out"), 1, config=config, user_id="alice",
        )
        return read.ocr_blocks[0].text

    for name, run in (("full_size", full_size), ("attached", attached)):
        with _Peaks() as peaks:
            started = time.monotonic()
            try:
                text = run()
            except decode_worker.DecodeError as exc:
                text = f"DecodeError: {exc.code}"
            seconds = time.monotonic() - started
        found[name] = {"text": text, "seconds": round(seconds, 1), **peaks.seen}
    return found


def _photo() -> tuple[bytes, list[str]]:
    """A printed page as a phone takes it, 3024 by 4032 with uneven light and grain, and its words."""
    size = (3024, 4032)
    dice = random.Random(1522)
    page = Image.linear_gradient("L").resize(size).point(lambda level: 190 + level // 6)
    draw = ImageDraw.Draw(page)
    font = ImageFont.truetype(FONT, 58)
    sent = []
    for line in range(40):
        words = dice.choices(PRINTED, k=dice.randint(6, 10))
        draw.text((180, 180 + line * 92), " ".join(words), fill=dice.randint(25, 60), font=font)
        sent += words
    page = Image.blend(page, Image.effect_noise(size, 40), 0.12)
    out = io.BytesIO()
    page.convert("RGB").save(out, "JPEG", quality=88)
    return out.getvalue(), sent


class _Peaks:
    """The most address space and memory one process took, the decode child or its Tesseract.

    Each is under the limit on its own, and `/proc` keeps its peaks.
    """

    def __enter__(self):
        self.seen = {"address_space": 0, "resident": 0}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join()

    def _watch(self):
        while not self._stop.wait(0.01):
            for entry in Path("/proc").glob("[0-9]*/status"):
                try:
                    status = entry.read_text()
                    command = (entry.parent / "cmdline").read_bytes()
                except OSError:
                    continue
                name = status.partition("\n")[0].removeprefix("Name:").strip()
                if name == "bwrap" or not (name == "tesseract" or b"istota.sandbox.decode_child" in command):
                    continue
                for key, line in (("address_space", "VmPeak"), ("resident", "VmHWM")):
                    value = re.search(rf"^{line}:\s+(\d+) kB", status, re.M)
                    if value:
                        self.seen[key] = max(self.seen[key], int(value[1]) * 1024)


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
