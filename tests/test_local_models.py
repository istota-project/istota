"""The pinned fetch every local model file goes through (`lib/local_models.py`)."""

import hashlib
import logging
import re
import subprocess
import sys
import types

import pytest

from istota.lib import local_models
from istota.lib.local_models import LocalModel, ModelFile, ModelFileError, fetch_model

GOOD = b"the pinned bytes"


class LocalEntryNotFoundError(FileNotFoundError):
    pass


class FakeHub:
    """`hf_hub_download` over a directory: `cached` is on disk, `remote` is served."""

    def __init__(self, folder, *, cached=None, remote=GOOD, unreachable=False):
        self.unreachable = unreachable
        self.path = folder / "model.bin"
        self.remote = remote
        self.calls = []
        if cached is not None:
            self.path.write_bytes(cached)

    def metadata(self, url, *, timeout):
        self.calls.append("reach")
        assert timeout <= 10
        if self.unreachable:
            raise TimeoutError("no answer")

    def download(self, repo, filename, *, revision, local_files_only=False, force_download=False):
        assert (repo, filename, revision) == ("org/model", "model.bin", "a" * 40)
        self.calls.append("local" if local_files_only else "forced" if force_download else "download")
        if self.path.exists() and not force_download:
            return str(self.path)
        if local_files_only:
            raise LocalEntryNotFoundError("not cached")
        self.path.write_bytes(self.remote)
        return str(self.path)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(local_models, "_failed_downloads", {})
    now = types.SimpleNamespace(at=1000.0)
    monkeypatch.setattr(local_models, "time", types.SimpleNamespace(monotonic=lambda: now.at))
    return now


@pytest.fixture
def model():
    return LocalModel(
        name="m", repo="org/model", revision="a" * 40, use="testing", memory_gb=1.0,
        files=(ModelFile("model.bin", hashlib.sha256(GOOD).hexdigest(), len(GOOD)),),
    )


@pytest.fixture
def hub(tmp_path, monkeypatch):
    def install(**kwargs):
        fake = FakeHub(tmp_path, **kwargs)
        package = types.ModuleType("huggingface_hub")
        package.hf_hub_download = fake.download
        package.get_hf_file_metadata = fake.metadata
        package.hf_hub_url = lambda repo, path, revision: f"{repo}/{revision}/{path}"
        errors = types.ModuleType("huggingface_hub.errors")
        errors.LocalEntryNotFoundError = LocalEntryNotFoundError
        monkeypatch.setitem(sys.modules, "huggingface_hub", package)
        monkeypatch.setitem(sys.modules, "huggingface_hub.errors", errors)
        return fake
    return install


class TestFetch:
    def test_a_cached_file_is_used_without_a_request(self, hub, model):
        fake = hub(cached=GOOD)
        assert fetch_model(model) == {"model.bin": fake.path}
        assert fake.calls == ["local"]

    def test_a_missing_file_is_downloaded(self, hub, model):
        fake = hub()
        assert fetch_model(model)["model.bin"].read_bytes() == GOOD
        assert fake.calls == ["local", "reach", "download"]

    def test_an_altered_cached_file_is_replaced(self, hub, model, caplog):
        fake = hub(cached=GOOD[::-1])
        with caplog.at_level(logging.INFO, "istota.local_models"):
            assert fetch_model(model)["model.bin"].read_bytes() == GOOD
        assert fake.calls == ["local", "reach", "forced"]
        assert "does not match" in caplog.text

    def test_a_download_with_another_digest_is_refused(self, hub, model):
        hub(remote=b"not what was pinned")
        with pytest.raises(ModelFileError, match="SHA-256"):
            fetch_model(model)

    def test_a_download_with_another_digest_is_not_left_behind(self, hub, model):
        """`local_copy` goes by size, so a wrong file of the right size would
        be loaded by the next process."""
        fake = hub(remote=GOOD[::-1])
        with pytest.raises(ModelFileError):
            fetch_model(model)
        assert not fake.path.exists()

    def test_a_silent_server_fails_before_the_download_starts_retrying(self, hub, model):
        fake = hub(unreachable=True)
        with pytest.raises(TimeoutError):
            fetch_model(model)
        assert fake.calls == ["local", "reach"]

    @pytest.mark.parametrize("cached", [None, b"something else", GOOD[::-1]])
    def test_without_downloading_it_only_answers(self, hub, model, cached):
        fake = hub(cached=cached)
        with pytest.raises(ModelFileError):
            fetch_model(model, download=False)
        assert fake.calls == ["local"]


class TestAfterAFailedDownload:
    """An install that cannot reach the Hub would wait on every embedding call,
    and a wrong file would be downloaded in full on every one."""

    def _fail(self, fake, model):
        with pytest.raises((TimeoutError, ModelFileError)):
            fetch_model(model)
        fake.calls.clear()

    def test_the_network_is_left_alone_for_five_minutes(self, hub, model, clock):
        fake = hub(unreachable=True)
        self._fail(fake, model)
        clock.at += 299
        with pytest.raises(ModelFileError, match="failed in the last few minutes"):
            fetch_model(model)
        assert fake.calls == ["local"]

    def test_it_is_tried_again_after_that(self, hub, model, clock):
        fake = hub(unreachable=True)
        self._fail(fake, model)
        clock.at += 300
        fake.unreachable = False
        assert fetch_model(model)["model.bin"].read_bytes() == GOOD

    def test_a_local_copy_that_appears_is_used_at_once(self, hub, model):
        fake = hub(unreachable=True)
        self._fail(fake, model)
        fake.path.write_bytes(GOOD)
        assert fetch_model(model) == {"model.bin": fake.path}

    def test_a_wrong_download_is_not_fetched_again_at_once(self, hub, model):
        fake = hub(remote=GOOD[::-1])
        self._fail(fake, model)
        with pytest.raises(ModelFileError, match="failed in the last few minutes"):
            fetch_model(model)
        assert fake.calls == ["local"]

    def test_a_missing_copy_without_downloading_is_not_a_failure(self, hub, model):
        fake = hub()
        with pytest.raises(ModelFileError):
            fetch_model(model, download=False)
        assert fetch_model(model)["model.bin"].read_bytes() == GOOD
        assert fake.calls == ["local", "local", "reach", "download"]

    def test_each_model_is_held_back_on_its_own(self, hub, model, clock):
        fake = hub()
        local_models._failed_downloads[("org/other", "b" * 40)] = clock.at
        assert fetch_model(model)["model.bin"] == fake.path


class TestTheRecords:
    def test_each_is_keyed_by_its_name_and_pinned(self):
        assert local_models.EMBEDDING.name in local_models.LOCAL_MODELS
        for name, model in local_models.LOCAL_MODELS.items():
            assert name == model.name
            assert re.fullmatch(r"[0-9a-f]{40}", model.revision), "a branch can move"
            assert model.files and model.use and model.memory_gb > 0
            for file in model.files:
                assert re.fullmatch(r"[0-9a-f]{64}", file.sha256)
                assert file.size > 0

    def test_importing_the_module_loads_no_runtime(self):
        probe = (
            "import sys; import istota.lib.local_models; "
            "print([m for m in ('huggingface_hub', 'onnxruntime', 'tokenizers', 'numpy', "
            "'faster_whisper', 'istota.memory') if m in sys.modules])"
        )
        proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=180)
        assert proc.stdout.strip() == "[]", proc.stderr[-2000:]
