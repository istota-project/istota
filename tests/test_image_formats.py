"""Which formats the call sites that open an image offer to Pillow.

Pillow tries every decoder it has unless it is given a list. `lib.image_formats`
is that list. The sweeps hold each `Image.open` to naming one and, under
`src/istota`, to being in the confined child (ISSUE-1506). The rest drives each
caller with a format it does not take.
"""

import ast
import io
import os
import re
import struct
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from istota import image_attachments
from istota.health import ocr as health_ocr
from istota.lib import image_formats
from istota.skills import browse
from istota.skills.transcribe.out_of_process import ocr_image_out_of_process
from istota.transport.whatsapp import outbound_media
from istota.webui import avatars

from .support.decode import decode_in_process

REPO = Path(__file__).resolve().parent.parent
SWEPT = [REPO / "src" / "istota", REPO / "docker" / "browser"]


#: The one module that may open an image or a clip. It is only ever a child process.
CHILD = REPO / "src" / "istota" / "sandbox" / "decode_child.py"


def _opens(source: str) -> list[tuple[int, bool]]:
    """`(line, names formats)` for each call to Pillow's `Image.open`."""
    tree = ast.parse(source)
    modules, functions = {"Image"}, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.asname for a in node.names if a.name == "PIL.Image" and a.asname}
        if isinstance(node, ast.ImportFrom) and node.module == "PIL":
            modules |= {a.asname for a in node.names if a.name == "Image" and a.asname}
        if isinstance(node, ast.ImportFrom) and node.module == "PIL.Image":
            functions |= {a.asname or a.name for a in node.names if a.name == "open"}
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "open":
            owner = func.value
            name = owner.attr if isinstance(owner, ast.Attribute) else getattr(owner, "id", None)
            hit = name in modules
        else:
            hit = isinstance(func, ast.Name) and func.id in functions
        if hit:
            named = any(
                k.arg == "formats" and not (isinstance(k.value, ast.Constant) and k.value.value is None)
                for k in node.keywords
            )
            found.append((node.lineno, named))
    return found


class TestEveryCallNamesItsFormats:
    def test_no_call_offers_every_decoder(self):
        calls = {
            f"{path.relative_to(REPO)}:{line}": named
            for root in SWEPT for path in root.rglob("*.py")
            for line, named in _opens(path.read_text(encoding="utf-8"))
        }

        assert len(calls) >= 4
        assert [where for where, named in calls.items() if not named] == []

    @pytest.mark.parametrize("source, named", [
        ("from PIL import Image\nImage.open(f)", False),
        ("import PIL.Image\nPIL.Image.open(f)", False),
        ("from PIL import Image as I\nI.open(f)", False),
        ("import PIL.Image as I\nI.open(f)", False),
        ("from PIL.Image import open as o\no(f)", False),
        ("from PIL import Image\nImage.open(f, formats=None)", False),
        ("from PIL import Image\nImage.open(f, formats=IMAGE_FORMATS)", True),
    ])
    def test_the_sweep_tells_them_apart(self, source, named):
        assert [found for _, found in _opens(source)] == [named]

    def test_the_sweep_leaves_other_opens_alone(self):
        assert _opens("import os\nos.open(p, 0)\nopen(p)\npath.open()") == []


def _decoder_uses(source: str) -> list[int]:
    """Lines that open an image or a clip, or could: any import of PyAV, a
    codec's own module, or Pillow's `ImageFile` parser."""
    found = [line for line, _ in _opens(source)]
    for node in ast.walk(ast.parse(source)):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names = [f"{node.module}.{alias.name}" for alias in node.names]
        for name in names:
            parts = name.split(".")
            if parts[0] in ("av", "cv2", "imageio", "pyheif") or "ImageFile" in parts:
                found.append(node.lineno)
    return found


#: The one other decoder: speech, for a runtime that takes samples and not files.
#: It is audio, and runs in the whisper CLI's own process, which the daemon starts
#: with a clean environment (`skills/whisper/out_of_process.py`). Samples of ten
#: minutes are 38 MB, so a second child would only pass them back.
SPEECH = "skills/whisper/engine.py"


class TestOnlyTheChildDecodes:
    def test_only_the_whisper_skill_reaches_the_speech_decoder(self):
        root = REPO / "src" / "istota"
        importers = {
            str(path.relative_to(root)) for path in root.rglob("*.py")
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, (ast.Import, ast.ImportFrom))
            and re.search(r"whisper(\.| import .*\b)engine\b", ast.unparse(node))
        }
        assert importers == {"skills/whisper/transcribe.py"}
        assert len(_decoder_uses((root / SPEECH).read_text(encoding="utf-8"))) == 1

    def test_nothing_else_opens_an_image_or_a_clip(self):
        root = REPO / "src" / "istota"
        found = {
            str(path.relative_to(root)): lines
            for path in root.rglob("*.py") if path not in (CHILD, root / SPEECH)
            if (lines := _decoder_uses(path.read_text(encoding="utf-8")))
        }
        assert found == {}

    def test_the_child_is_where_they_are(self):
        assert len(_decoder_uses(CHILD.read_text(encoding="utf-8"))) >= 4

    @pytest.mark.parametrize("source", [
        "from PIL import Image\nImage.open(f, formats=IMAGE_FORMATS)",
        "import av\nav.open(f)", "from av import open", "from PIL import ImageFile",
        "def f():\n    import av.container\n",
    ])
    def test_the_sweep_sees_each_spelling(self, source):
        assert _decoder_uses(source)

    def test_only_the_worker_names_the_child(self):
        """Running an operation of the child in this process would be a decode here."""
        named = [
            str(path.relative_to(REPO)) for path in (REPO / "src").rglob("*.py")
            if path != CHILD and "decode_child" in path.read_text(encoding="utf-8")
            and any(
                isinstance(node, (ast.Import, ast.ImportFrom))
                and "decode_child" in ast.unparse(node)
                for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            )
        ]
        assert named == ["src/istota/sandbox/decode_worker.py"]


class TestTheList:
    @pytest.mark.parametrize("name", [*image_formats.IMAGE_FORMATS, "HEIF"])
    def test_each_format_opens(self, name):
        formats = image_formats.openable_formats()
        buffer = io.BytesIO()
        Image.new("RGB", (32, 24), (10, 20, 30)).save(buffer, name)

        with Image.open(buffer, formats=formats) as opened:
            assert opened.format == name
            assert opened.size == (32, 24)

    def test_every_accepted_extension_has_a_format(self):
        # First, because it registers the HEIF extensions the lookup reads.
        openable = set(image_formats.openable_formats())
        formats = {
            Image.registered_extensions()[f".{ext}"] for ext in image_attachments.IMAGE_EXTENSIONS
        }
        assert formats == openable

    def test_the_avatar_formats_are_in_it(self):
        assert avatars.ACCEPTED_FORMATS <= set(image_formats.openable_formats())

    def test_heif_is_left_out_when_its_plugin_is_missing(self, monkeypatch):
        # Pillow raises KeyError for a name it has no decoder registered under.
        monkeypatch.setitem(sys.modules, "pillow_heif", None)
        monkeypatch.delitem(Image.OPEN, "HEIF", raising=False)

        assert image_formats.openable_formats() == image_formats.IMAGE_FORMATS


def _psd() -> bytes:
    """A complete 8x8 grayscale PSD."""
    header = b"8BPS" + struct.pack(">H6xHIIHH", 1, 1, 8, 8, 8, 1)
    return header + struct.pack(">III", 0, 0, 0) + struct.pack(">H", 0) + bytes(64)


class TestAFormatOutsideTheList:
    """A PSD named `.png`, handed to each call site."""

    @pytest.fixture
    def psd(self, tmp_path):
        path = tmp_path / "picture.png"
        path.write_bytes(_psd())
        with Image.open(path) as opened:
            assert opened.format == "PSD"
            opened.load()
        return path

    def test_attachment(self, psd, tmp_path):
        prep = image_attachments.prepare_image_attachments(
            [str(psd)], out_dir=tmp_path / "out", task_id=1,
        )
        assert prep.images == []
        assert "could not be decoded" in prep.ocr_blocks[0].detail

    def test_avatar(self, psd):
        with pytest.raises(avatars.AvatarError) as refused:
            avatars.normalize(psd.read_bytes(), declared_format="image/png", max_bytes=1 << 20)
        assert "could not read" in str(refused.value)

    def test_outbound_media(self, psd):
        assert outbound_media.reencode_bytes(psd.read_bytes()) is None

    def test_health_ocr(self, psd):
        assert health_ocr._ocr_image(psd) is None

    def test_ocr(self, psd):
        assert "cannot identify" in ocr_image_out_of_process(str(psd))["error"]

    def test_capture_resize(self, psd):
        content, error = browse._resize_capture(psd.read_bytes(), "image/png", (4, 4))
        assert content is None
        assert error.startswith("UnidentifiedImageError")


@pytest.mark.parametrize("name", ["HEIF", "MPO"])
def test_health_ocr_hands_tesseract_a_format_it_takes(tmp_path, monkeypatch, name):
    """pytesseract saves the image under its own format, and takes neither of these."""
    from pytesseract import pytesseract as tesseract

    image_formats.openable_formats()
    path = tmp_path / "photo.jpg"
    picture = Image.new("RGB", (32, 24), (10, 20, 30))
    extra = {"save_all": True, "append_images": [picture]} if name == "MPO" else {}
    picture.save(path, name, **extra)
    monkeypatch.setattr("pytesseract.image_to_string", lambda image, lang=None: tesseract.prepare(image)[1])
    decode_in_process(monkeypatch)

    assert health_ocr._ocr_image(path) == "PNG"


@pytest.mark.parametrize("mode, name, options", [
    ("RGBA", "WEBP", {"lossless": True, "exact": True}),
    ("LA", "PNG", {}),
    ("I;16", "PNG", {}),
    ("I;16", "TIFF", {}),
])
def test_health_ocr_leaves_the_pixels_to_tesseract(tmp_path, monkeypatch, mode, name, options):
    """pytesseract puts transparency on white itself, and needs the alpha to do it."""
    path = tmp_path / "scan"
    Image.new(mode, (32, 24)).save(path, name, **options)
    seen = []
    monkeypatch.setattr(
        "pytesseract.image_to_string", lambda image, lang=None: seen.append(image.mode) or "",
    )
    decode_in_process(monkeypatch)

    health_ocr._ocr_image(path)

    assert seen == [mode]


def _lossless_jpeg(width: int, height: int) -> bytes:
    """A flat grey lossless JPEG (SOF3): every difference is zero, one bit each."""
    def segment(marker: int, body: bytes) -> bytes:
        return bytes([0xFF, marker]) + struct.pack(">H", len(body) + 2) + body

    frame = struct.pack(">BHHB", 8, height, width, 3) + b"".join(
        bytes([component, 0x11, 0]) for component in (1, 2, 3)
    )
    table = bytes([0x00, 1, *[0] * 15, 0])
    scan = bytes([3, 1, 0, 2, 0, 3, 0, 1, 0, 0])
    return (
        b"\xff\xd8" + segment(0xC3, frame) + segment(0xC4, table) + segment(0xDA, scan)
        + bytes((width * height * 3 + 7) // 8) + b"\xff\xd9"
    )


#: `(size, answer, script)`. The size makes each call site ask for a scaled decode.
LOSSLESS = {
    "attachment": ((3200, 320), "it could not be prepared", """
from istota.image_attachments import prepare_image_attachments
prep = prepare_image_attachments([str(path)], out_dir=path.parent / "out", task_id=1)
print("decoded" if prep.images else prep.ocr_blocks[0].detail)
"""),
    "avatar": ((1600, 1600), "could not read that image", """
from istota.webui import avatars
try:
    avatars.normalize(path.read_bytes(), declared_format=None, max_bytes=1 << 24)
    print("decoded")
except avatars.AvatarError as refused:
    print(refused)
"""),
    "outbound": ((6400, 640), "decoded", """
from istota.transport.whatsapp.outbound_media import reencode_bytes
print("decoded" if reencode_bytes(path.read_bytes()) else "refused")
"""),
}


@pytest.mark.parametrize("site", sorted(LOSSLESS))
def test_a_lossless_jpeg_ends_in_an_answer(site, tmp_path):
    """In a child, so a decoder that dies fails this test and not the worker.

    Its config turns the sandbox off, since Linux refuses the decode where no
    namespace can be made.
    """
    size, answer, script = LOSSLESS[site]
    path = tmp_path / "photo.jpg"
    path.write_bytes(_lossless_jpeg(*size))
    with Image.open(path, formats=("JPEG",)) as opened:
        assert opened.size == size
    config = tmp_path / "config.toml"
    config.write_text("[security]\nsandbox_enabled = false\n")

    result = subprocess.run(
        [sys.executable, "-c", f"import sys, pathlib\npath = pathlib.Path(sys.argv[1])\n{script}",
         str(path)],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "ISTOTA_CONFIG_PATH": str(config)},
    )
    assert result.returncode == 0, f"exit {result.returncode}\n{result.stderr[-2000:]}"
    assert answer in result.stdout
