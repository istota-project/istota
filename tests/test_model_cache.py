"""`istota local-models list|remove|prune` over a real Hugging Face cache layout.

Every test works on a cache under `tmp_path`, scanned and deleted through
`huggingface_hub` itself, so what survives is what its own rules leave.
"""

import argparse
import hashlib
import json

import pytest

from istota import cli
from istota.config import Config
from istota.lib import local_models
from istota.lib.local_models import LocalModel, ModelFile
from istota.maintenance import model_cache
from istota.maintenance.model_cache import Usage

PINNED = "a" * 40
OLDER = "b" * 40


def _file(path, content):
    return ModelFile(path, hashlib.sha256(content).hexdigest(), len(content))


def _model(name, repo, files, **kwargs):
    return LocalModel(
        name=name, repo=repo, revision=PINNED, use="testing", memory_gb=kwargs.pop("memory_gb", 1.0),
        files=tuple(_file(path, content) for path, content in files.items()), **kwargs,
    )


SPEECH_FILES = {"config.json": b"{}", "model.bin": b"speech weights"}
EMBED_FILES = {"onnx/model.onnx": b"onnx weights", "tokenizer.json": b"tokens"}


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    from huggingface_hub import constants

    root = tmp_path / "hub"
    root.mkdir()
    monkeypatch.setattr(constants, "HF_HUB_CACHE", str(root))
    monkeypatch.setattr(constants, "HF_HOME", str(tmp_path))
    speech = _model("speech", "org/speech", SPEECH_FILES)
    embed = _model("embed", "org/embed", EMBED_FILES, superseded=("model.safetensors",))
    monkeypatch.setattr(local_models, "LOCAL_MODELS", {"speech": speech, "embed": embed})
    return root


def put(cache, repo, revision, files, ref=None):
    """One cached revision as the Hub client lays it out."""
    folder = cache / f"models--{repo.replace('/', '--')}"
    for path, content in files.items():
        blob = folder / "blobs" / hashlib.sha256(content).hexdigest()
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(content)
        link = folder / "snapshots" / revision / path
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(blob)
    if ref:
        (folder / "refs").mkdir(exist_ok=True)
        (folder / "refs" / ref).write_text(revision)
    return folder


def tree(folder):
    """Every file under `folder` with its content, a broken link included as None."""
    return {
        str(p.relative_to(folder)): p.read_bytes() if p.exists() else None
        for p in folder.rglob("*") if p.is_symlink() or not p.is_dir()
    }


NOTHING_USED = Usage(in_use=frozenset(), never={})


class TestList:
    def test_each_state(self, cache):
        put(cache, "org/speech", PINNED, SPEECH_FILES)
        rows = {row["name"]: row for row in model_cache.list_models(Usage(frozenset({"embed"}), {}))}
        assert rows["speech"]["state"] == "installed, not in use"
        assert rows["embed"]["state"] == "not installed"
        assert rows["embed"]["wanted"] is True
        put(cache, "org/embed", PINNED, EMBED_FILES)
        rows = {row["name"]: row for row in model_cache.list_models(Usage(frozenset({"embed"}), {}))}
        assert rows["embed"]["state"] == "in use"
        assert rows["embed"]["size"] == len(b"onnx weights") + len(b"tokens")

    def test_half_a_model_is_not_installed(self, cache):
        put(cache, "org/speech", PINNED, {"config.json": b"{}"})
        put(cache, "org/embed", PINNED, {**EMBED_FILES, "tokenizer.json": b"cut"})
        assert {row["state"] for row in model_cache.list_models(NOTHING_USED)} == {"not installed"}

    def test_it_never_hashes(self, cache, monkeypatch):
        put(cache, "org/speech", PINNED, SPEECH_FILES)
        monkeypatch.setattr(local_models.hashlib, "file_digest", None)
        assert len(model_cache.list_models(NOTHING_USED)) == 2

    def test_with_no_cache_at_all(self, cache):
        cache.rmdir()
        assert {row["state"] for row in model_cache.list_models(NOTHING_USED)} == {"not installed"}
        assert model_cache.prune(NOTHING_USED, apply=True) == []


class TestRemove:
    def test_the_model_goes_and_everything_else_stays(self, cache):
        speech = put(cache, "org/speech", PINNED, SPEECH_FILES, ref="main")
        embed = put(cache, "org/embed", PINNED, EMBED_FILES)
        foreign = put(cache, "someone/else", PINNED, SPEECH_FILES, ref="main")
        before = tree(embed), tree(foreign)
        result = model_cache.remove_model("speech", NOTHING_USED)
        assert result["removed"] is True
        assert result["freed"] == len(b"{}") + len(b"speech weights")
        assert not speech.exists()
        assert (tree(embed), tree(foreign)) == before

    def test_a_fork_with_the_same_commit_is_not_the_model(self, cache):
        """The Hub client looks a revision up by its hash alone, over the whole
        cache, and a fork shares its parent's commits."""
        forks = [put(cache, f"fork{i}/speech", PINNED, SPEECH_FILES) for i in range(8)]
        speech = put(cache, "org/speech", PINNED, SPEECH_FILES)
        model_cache.remove_model("speech", NOTHING_USED)
        assert not speech.exists()
        assert all(fork.exists() for fork in forks)

    def test_another_programs_files_in_the_same_revision_stay(self, cache):
        folder = put(cache, "org/speech", PINNED, {**SPEECH_FILES, "other.bin": b"theirs"}, ref="main")
        model_cache.remove_model("speech", NOTHING_USED)
        assert sorted(tree(folder).values()) == sorted([b"theirs", b"theirs", PINNED.encode()])

    def test_a_blob_another_revision_uses_stays(self, cache):
        folder = put(cache, "org/speech", PINNED, SPEECH_FILES)
        put(cache, "org/speech", OLDER, {"config.json": b"{}"}, ref="main")
        model_cache.remove_model("speech", NOTHING_USED)
        assert (folder / "snapshots" / OLDER / "config.json").read_bytes() == b"{}"
        assert None not in tree(folder).values()
        assert b"speech weights" not in tree(folder).values()

    def test_the_model_in_use_needs_force(self, cache):
        folder = put(cache, "org/speech", PINNED, SPEECH_FILES)
        usage = Usage(frozenset({"speech"}), {}, takeover={"speech": "Nothing is transcribed."})
        with pytest.raises(model_cache.InUseError, match="Nothing is transcribed"):
            model_cache.remove_model("speech", usage)
        assert folder.exists()
        assert model_cache.remove_model("speech", usage, force=True)["takeover"] == "Nothing is transcribed."
        assert not folder.exists()

    def test_a_model_that_is_not_there(self, cache):
        assert model_cache.remove_model("speech", NOTHING_USED)["removed"] is False

    def test_an_interrupted_download_goes_too(self, cache):
        folder = put(cache, "org/speech", PINNED, {"config.json": b"{}"})
        (folder / "blobs" / "x.incomplete").write_bytes(b"part")
        assert model_cache.remove_model("speech", NOTHING_USED)["removed"] is True
        assert not folder.exists()

    @pytest.mark.parametrize("name", ["nope", "org/speech", "../speech", ""])
    def test_an_unknown_name_is_refused(self, cache, name):
        put(cache, "org/speech", PINNED, SPEECH_FILES)
        with pytest.raises(KeyError):
            model_cache.remove_model(name, NOTHING_USED)

    def test_a_failed_deletion_is_not_reported_as_done(self, cache, monkeypatch):
        """The Hub client logs a permission error and carries on. The links go
        first, so what is left behind has nothing that points at it."""
        put(cache, "org/speech", PINNED, {**SPEECH_FILES, "README.md": b"hi"})
        from huggingface_hub.utils import _cache_manager
        real = _cache_manager._try_delete_path
        monkeypatch.setattr(
            _cache_manager, "_try_delete_path",
            lambda path, path_type: None if path_type == "blob" else real(path, path_type),
        )
        with pytest.raises(OSError, match="speech"):
            model_cache.remove_model("speech", NOTHING_USED)

    @pytest.mark.parametrize("beside", [{}, {"README.md": b"hi"}])
    @pytest.mark.parametrize("older", [{}, {"config.json": b"{}"}])
    def test_a_link_out_of_the_repository_goes_without_its_target(self, cache, beside, older):
        """Somebody who linked one copy into two repositories to save space."""
        other = put(cache, "someone/else", OLDER, {"weights.bin": SPEECH_FILES["model.bin"]})
        speech = put(cache, "org/speech", PINNED, {"config.json": b"{}", **beside})
        if older:
            put(cache, "org/speech", OLDER, older)
        link = speech / "snapshots" / PINNED / "model.bin"
        link.symlink_to((other / "snapshots" / OLDER / "weights.bin").resolve())
        before = tree(other)

        result = model_cache.remove_model("speech", NOTHING_USED)

        assert result["removed"] and not link.is_symlink()
        assert result["freed"] == (0 if older else 2)
        assert tree(other) == before

    def test_a_repository_the_client_cannot_read_is_an_error(self, cache):
        folder = put(cache, "org/speech", PINNED, SPEECH_FILES)
        (folder / "refs").mkdir()
        (folder / "refs" / "main").write_text(OLDER)
        before = tree(cache)
        with pytest.raises(model_cache.DamagedCacheError, match="models--org--speech"):
            model_cache.remove_model("speech", NOTHING_USED)
        (item,) = model_cache.prune(NOTHING_USED, apply=True)
        assert (item["name"], item["deletable"]) == ("speech", False)
        assert tree(cache) == before


class TestPrune:
    @pytest.mark.parametrize("there", [{}, {"model.safetensors": b"torch"}])
    def test_a_download_in_progress_is_left_alone(self, cache, there):
        """The client makes the revision's directory before the bytes arrive."""
        folder = put(cache, "org/embed", PINNED, there)
        (folder / "snapshots" / PINNED).mkdir(parents=True, exist_ok=True)
        (folder / "blobs").mkdir(exist_ok=True)
        (folder / "blobs" / "x.incomplete").write_bytes(b"half")

        items = model_cache.prune(Usage(frozenset({"embed"}), {}), apply=True)

        assert len(items) == len(there)
        assert tree(folder) == {"blobs/x.incomplete": b"half"}
        assert (folder / "snapshots" / PINNED).is_dir()

    def _fill(self, cache):
        put(cache, "org/speech", PINNED, SPEECH_FILES)
        put(cache, "org/speech", OLDER, {"config.json": b"{}", "model.bin": b"old weights"}, ref="main")
        put(cache, "org/embed", PINNED, {**EMBED_FILES, "model.safetensors": b"torch", "README.md": b"hi"})
        put(cache, "someone/else", OLDER, {"model.safetensors": b"torch"}, ref="main")

    def test_without_yes_it_lists_and_deletes_nothing(self, cache):
        self._fill(cache)
        before = tree(cache)
        items = model_cache.prune(NOTHING_USED)
        assert tree(cache) == before
        assert {(i["name"], i["kind"], i["deletable"]) for i in items} == {
            ("speech", "revision", True), ("embed", "superseded", True),
            ("speech", "model", False), ("embed", "model", False),
        }
        assert "someone/else" not in json.dumps(items)
        sizes = {(i["name"], i["kind"]): i["size"] for i in items}
        assert sizes["speech", "revision"] == len(b"old weights")
        assert sizes["embed", "superseded"] == len(b"torch")

    def test_with_yes_only_the_deletable_go(self, cache):
        self._fill(cache)
        foreign = tree(cache / "models--someone--else")
        items = model_cache.prune(NOTHING_USED, apply=True)
        assert [i["deleted"] for i in items if i["deletable"]] == [True, True]
        assert not any(i.get("deleted") for i in items if not i["deletable"])
        speech = tree(cache / "models--org--speech")
        assert b"old weights" not in speech.values() and None not in speech.values()
        assert all(row["state"] == "installed, not in use" for row in model_cache.list_models(NOTHING_USED))
        embed = tree(cache / "models--org--embed")
        assert b"torch" not in embed.values() and b"hi" in embed.values() and None not in embed.values()
        assert tree(cache / "models--someone--else") == foreign
        assert not any(i["deletable"] for i in model_cache.prune(NOTHING_USED))

    def test_a_model_these_settings_can_never_load_goes(self, cache):
        put(cache, "org/speech", PINNED, SPEECH_FILES)
        items = model_cache.prune(Usage(frozenset(), {"speech": "needs 10 GB"}), apply=True)
        assert [(i["name"], i["why"], i["deleted"]) for i in items] == [("speech", "needs 10 GB", True)]
        assert list(cache.glob("models--*")) == []

    def test_a_model_in_use_is_not_mentioned(self, cache):
        put(cache, "org/speech", PINNED, SPEECH_FILES)
        assert model_cache.prune(Usage(frozenset({"speech"}), {}), apply=True) == []
        assert model_cache.list_models(NOTHING_USED)[0]["state"].startswith("installed")

    def test_weights_shared_with_an_old_revision_go_once_both_are(self, cache):
        put(cache, "org/embed", PINNED, {**EMBED_FILES, "model.safetensors": b"torch"})
        put(cache, "org/embed", OLDER, {"model.safetensors": b"torch"}, ref="main")
        model_cache.prune(NOTHING_USED, apply=True)
        assert b"torch" not in tree(cache).values()


class TestRetired:
    """The Whisper models of earlier releases, which nothing loads any more."""

    REPO = "Systran/faster-whisper-small"

    def test_prune_offers_and_deletes_them(self, cache):
        old = put(cache, self.REPO, OLDER, SPEECH_FILES, ref="main")
        other = put(cache, "Systran/faster-whisper-medium.en", OLDER, SPEECH_FILES, ref="main")
        (item,) = model_cache.prune(NOTHING_USED)
        assert (item["name"], item["deletable"]) == ("whisper-small", True)
        assert item["size"] == sum(map(len, SPEECH_FILES.values())) and old.exists()
        (item,) = model_cache.prune(NOTHING_USED, apply=True)
        assert item["deleted"] and not old.exists()
        assert other.exists(), "Istota never downloaded that one"

    def test_a_link_to_another_repositorys_copy_goes_without_it(self, cache):
        other = put(cache, "someone/else", PINNED, SPEECH_FILES)
        old = put(cache, self.REPO, OLDER, {"config.json": b"{}"})
        (old / "snapshots" / OLDER / "model.bin").symlink_to(
            (other / "snapshots" / PINNED / "model.bin").resolve())
        before = tree(other)
        model_cache.prune(NOTHING_USED, apply=True)
        assert not old.exists() and tree(other) == before


class TestAConfiguredFile:
    """`[transcription] model` naming a file outside the registry."""

    ID = "someone/speech-gguf/model.gguf"
    FILES = {"model.gguf": b"their weights"}

    @pytest.fixture
    def resolved(self, tmp_path):
        content = self.FILES["model.gguf"]
        record = {"commit": PINNED, "sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}
        path = tmp_path / "istota-models.json"
        path.write_text(json.dumps({self.ID: record}))
        return path

    def test_it_is_listed_before_it_is_downloaded(self, cache):
        usage = Usage(frozenset({self.ID}), {}, unresolved=self.ID)
        rows = {row["name"]: row for row in model_cache.list_models(usage)}
        assert (rows[self.ID]["wanted"], rows[self.ID]["installed"], rows[self.ID]["size"]) == (True, False, None)

    def test_in_use_it_stays_and_removing_it_forgets_its_commit(self, cache, resolved):
        put(cache, "someone/speech-gguf", PINNED, self.FILES)
        usage = Usage(frozenset({self.ID}), {})
        assert {row["name"]: row["state"] for row in model_cache.list_models(usage)}[self.ID] == "in use"
        assert model_cache.prune(usage, apply=True) == []
        assert model_cache.remove_model(self.ID, usage, force=True)["removed"]
        assert json.loads(resolved.read_text()) == {}

    def test_the_same_file_under_a_pinned_id_stays_while_that_is_in_use(self, cache, resolved):
        put(cache, "someone/speech-gguf", PINNED, self.FILES)
        records = json.loads(resolved.read_text())
        pinned = f"{self.ID}@{PINNED}"
        resolved.write_text(json.dumps({**records, pinned: records[self.ID]}))
        usage = Usage(frozenset({pinned}), {})
        before = tree(cache)
        with pytest.raises(model_cache.InUseError, match="same file"):
            model_cache.remove_model(self.ID, usage)
        assert tree(cache) == before

    def test_prune_leaves_the_rest_of_its_repository(self, cache, resolved):
        put(cache, "someone/speech-gguf", PINNED, self.FILES)
        put(cache, "someone/speech-gguf", OLDER, {"model.gguf": b"a version somebody else downloaded"})
        before = tree(cache)
        items = model_cache.prune(NOTHING_USED, apply=True)
        assert [(item["name"], item["deletable"]) for item in items] == [(self.ID, False)]
        assert tree(cache) == before

    def test_a_file_of_a_registry_repository_at_another_commit(self, cache, tmp_path):
        """Another size of a model Istota knows, from the same repository."""
        content = b"another size"
        name = "org/speech/big.gguf"
        (tmp_path / "istota-models.json").write_text(json.dumps({name: {
            "commit": OLDER, "sha256": hashlib.sha256(content).hexdigest(), "size": len(content),
        }}))
        put(cache, "org/speech", OLDER, {"big.gguf": content})
        assert model_cache.prune(Usage(frozenset({name}), {}), apply=True) == []


class TestUsage:
    """What the settings pick, `model_cache.usage`."""

    @pytest.fixture(autouse=True)
    def machine(self, monkeypatch, tmp_path):
        monkeypatch.undo()
        from huggingface_hub import constants

        from istota.skills.whisper import models

        monkeypatch.setattr(constants, "HF_HOME", str(tmp_path))
        monkeypatch.setattr(models, "engine_installed", lambda: True)
        self.models, self.monkeypatch = models, monkeypatch

    def _usage(self, memory_search=True, model="cohere-2b", disabled=()):
        config = Config()
        config.memory_search.enabled = memory_search
        config.transcription.model = model
        config.disabled_skills = frozenset(disabled)
        return model_cache.usage(config)

    def test_the_defaults(self):
        usage = self._usage()
        assert usage.in_use == {"all-MiniLM-L6-v2", "cohere-2b", "language-detector"}
        assert set(usage.takeover) == usage.in_use
        assert (usage.never, usage.unresolved) == ({}, None)

    def test_memory_search_off(self):
        usage = self._usage(memory_search=False)
        assert "all-MiniLM-L6-v2" in usage.never and "all-MiniLM-L6-v2" not in usage.in_use

    @pytest.mark.parametrize("off", [{"model": ""}, {"disabled": ["whisper"]}])
    def test_transcription_off(self, off):
        usage = self._usage(**off)
        assert usage.in_use == {"all-MiniLM-L6-v2"}
        assert set(usage.never) == {"cohere-2b", "cohere-nano", "language-detector"}

    def test_without_the_transcription_packages(self):
        self.monkeypatch.setattr(self.models, "engine_installed", lambda: False)
        usage = self._usage()
        assert usage.in_use == {"all-MiniLM-L6-v2"}
        assert usage.never == {}, "missing packages are no reason to delete a model"

    def test_a_file_nobody_has_resolved_yet(self):
        usage = self._usage(model="org/repo/model.gguf")
        assert usage.unresolved == "org/repo/model.gguf" and usage.unresolved in usage.in_use


class TestCommand:
    def _run(self, monkeypatch, capsys, usage=NOTHING_USED, **args):
        monkeypatch.setattr(cli, "load_config", lambda *a, **k: None)
        monkeypatch.setattr(model_cache, "usage", lambda config: usage)
        ns = argparse.Namespace(config=None, json=False, **args)
        code = cli.cmd_local_models(ns)
        out = capsys.readouterr()
        return code, out.out, out.err

    def test_list(self, cache, monkeypatch, capsys):
        put(cache, "org/speech", PINNED, SPEECH_FILES)
        code, out, _ = self._run(monkeypatch, capsys, local_models_action="list")
        assert code == 0
        assert "speech" in out and "installed, not in use" in out

    def test_prune_says_how_to_delete(self, cache, monkeypatch, capsys):
        folder = put(cache, "org/speech", OLDER, SPEECH_FILES)
        code, out, _ = self._run(monkeypatch, capsys, local_models_action="prune", yes=False)
        assert code == 0 and "--yes" in out and folder.exists()
        code, out, _ = self._run(monkeypatch, capsys, local_models_action="prune", yes=True)
        assert code == 0 and not folder.exists()

    def test_remove_in_use_and_unknown(self, cache, monkeypatch, capsys):
        folder = put(cache, "org/speech", PINNED, SPEECH_FILES)
        usage = Usage(frozenset({"speech"}), {}, takeover={"speech": "Nothing is transcribed."})
        code, _, err = self._run(monkeypatch, capsys, usage, local_models_action="remove", name="speech", force=False)
        assert code == 1 and "--force" in err and "Nothing is transcribed." in err and folder.exists()
        code, _, err = self._run(monkeypatch, capsys, local_models_action="remove", name="zzz", force=True)
        assert code == 1 and "embed, speech" in err

    def test_download_uses_the_one_fetch(self, cache, monkeypatch, capsys):
        fetched = []
        monkeypatch.setattr(local_models, "fetch_model", lambda model: fetched.append(model.name) or {})
        code, out, _ = self._run(monkeypatch, capsys, local_models_action="download", name="speech")
        assert (code, fetched) == (0, ["speech"])

        def fail(model):
            raise local_models.ModelFileError("wrong digest")
        monkeypatch.setattr(local_models, "fetch_model", fail)
        code, _, err = self._run(monkeypatch, capsys, local_models_action="download", name="speech")
        assert code == 1 and "wrong digest" in err

    def test_the_configured_file_before_it_was_ever_downloaded(self, cache, monkeypatch, capsys):
        name = "someone/speech-gguf/model.gguf"
        usage = Usage(frozenset({name}), {}, unresolved=name)
        _, out, _ = self._run(monkeypatch, capsys, usage, local_models_action="list")
        assert name in out and "not downloaded yet" in out
        resolved = _model(name, "someone/speech-gguf", {"model.gguf": b"w"})
        fetched = []
        monkeypatch.setattr(local_models, "resolve", lambda ref: resolved)
        monkeypatch.setattr(local_models, "fetch_model", lambda model: fetched.append(model) or {})
        code, _, _ = self._run(monkeypatch, capsys, usage, local_models_action="download", name=name)
        assert (code, fetched) == (0, [resolved])
        code, out, _ = self._run(monkeypatch, capsys, usage, local_models_action="remove", name=name, force=False)
        assert code == 0 and "not installed" in out

    def test_a_file_that_is_not_configured_is_no_name(self, cache, monkeypatch, capsys):
        code, _, err = self._run(
            monkeypatch, capsys, local_models_action="download", name="someone/speech-gguf/model.gguf")
        assert code == 1 and "no model is called" in err

    def test_the_parser_knows_the_verbs(self):
        args = cli.build_parser().parse_args(["local-models", "remove", "speech", "--force"])
        assert args.local_models_action == "remove" and args.force
