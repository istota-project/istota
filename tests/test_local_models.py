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


@pytest.fixture
def model():
    return LocalModel(
        name="m", repo="org/model", revision="a" * 40,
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


class TestTheRecords:
    def test_each_is_keyed_by_its_name_and_pinned(self):
        assert local_models.EMBEDDING.name in local_models.LOCAL_MODELS
        for name, model in local_models.LOCAL_MODELS.items():
            assert name == model.name
            assert re.fullmatch(r"[0-9a-f]{40}", model.revision), "a branch can move"
            assert model.files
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
