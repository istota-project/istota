"""What each caller of the decode worker says when no picture comes back.

A decoder that crashes, hangs, answers too much or answers rubbish is "that
image could not be read" everywhere, as a corrupt file always was, and never an
exception. `tests/test_decode_worker.py` drives the attachment path.
"""

import io

import pytest
from PIL import Image

from istota.config import Config
from istota.health import ocr as health_ocr
from istota.location import share_maps
from istota.sandbox import child_pipe, decode_child, decode_worker
from istota.skills import browse
from istota.skills.transcribe.out_of_process import ocr_image_out_of_process
from istota.transport.whatsapp import gif_frames, outbound_media
from istota.webui import avatars


def _raise(exc):
    def exchange(*args, **kwargs):
        raise exc

    return exchange


def _reply(raw):
    return lambda *args, **kwargs: raw


def _picture(size, fmt) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size).save(out, fmt)
    return out.getvalue()


#: A picture of a size nobody asked for, which the claims around it name truly.
_ODD = _picture((3, 5), "BMP")

MISBEHAVIOUR = {
    "crash": _raise(child_pipe.ChildFailed(-11)),
    "hang": _raise(child_pipe.ChildTimeout("timed out")),
    "flood": _raise(child_pipe.ChildTooLarge("over")),
    "not started": _raise(child_pipe.ChildNotStarted("no")),
    "silence": _reply(b""),
    "rubbish": _reply(b"\x00\x00\x00\x02[]" + b"x" * 40),
    "no fields": _reply(decode_child.pack({"ok": True, "fields": {}, "blobs": []})),
    "another picture": _reply(decode_child.pack(
        {"ok": True, "fields": {"size": [3, 5], "output_format": "PNG"}, "blobs": [len(_ODD)]},
        _ODD,
    )),
}


@pytest.fixture(params=sorted(MISBEHAVIOUR))
def misbehaving(request, monkeypatch):
    monkeypatch.setattr(child_pipe, "exchange", MISBEHAVIOUR[request.param])


@pytest.fixture
def png(tmp_path):
    path = tmp_path / "a.png"
    Image.new("RGB", (40, 30)).save(path)
    return path


def _config(tmp_path):
    return Config(db_path=tmp_path / "istota.db", temp_dir=tmp_path / "tmp")


@pytest.mark.usefixtures("misbehaving")
class TestEachSite:
    def test_a_whatsapp_send_goes_without_its_picture(self, png, tmp_path):
        assert outbound_media.stage_image_bytes(_config(tmp_path), png.read_bytes()) is None

    def test_a_location_map_is_not_used(self, tmp_path):
        rendered = _picture((share_maps.WIDTH, share_maps.HEIGHT), "PNG")
        assert share_maps._checked(rendered, _config(tmp_path)) is None

    def test_an_avatar_is_refused(self, png):
        with pytest.raises(avatars.AvatarError):
            avatars.normalize(png.read_bytes(), declared_format=None, max_bytes=1 << 20)

    def test_a_health_scan_has_no_text(self, png):
        assert health_ocr._ocr_image(png) is None

    def test_a_capture_is_an_error(self, png):
        content, error = browse._resize_capture(png.read_bytes(), "image/png", (20, 15))
        assert content is None and error

    def test_ocr_is_an_error_result(self, png):
        assert ocr_image_out_of_process(str(png))["status"] == "error"

    def test_a_gif_has_no_still(self, png, tmp_path):
        out = tmp_path / "still.jpg"
        assert gif_frames.extract_frames(str(png), str(out)) in ("no_result", "timed_out")
        assert not out.exists()


class TestAHostThatCannotDecode:
    """This host's trouble is not reported as the picture's."""

    @pytest.fixture(autouse=True)
    def _unconfined(self, monkeypatch):
        monkeypatch.setattr(decode_worker, "must_confine", lambda config=None: True)
        monkeypatch.setattr(decode_worker, "wrap", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            child_pipe, "exchange", lambda *a, **k: pytest.fail("a child was started"),
        )

    def test_nothing_is_decoded_unconfined(self, png, tmp_path):
        with pytest.raises(avatars.AvatarError) as refused:
            avatars.normalize(png.read_bytes(), declared_format=None, max_bytes=1 << 20)
        assert refused.value.status == 500
        assert outbound_media.stage_image_bytes(_config(tmp_path), png.read_bytes()) is None
        assert "confine" in ocr_image_out_of_process(str(png))["error"]
        assert health_ocr._ocr_image(png) is None
        assert gif_frames.extract_frames(str(png), str(tmp_path / "o.jpg"))
        assert browse._resize_capture(png.read_bytes(), "image/png", (20, 15))[0] is None
