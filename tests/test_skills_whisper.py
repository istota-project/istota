"""Tests for the whisper transcription skill."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from istota.config import Config
from istota.lib import local_models
from istota.skills.whisper import models, setup_env
from istota.skills.whisper.cli import build_parser, cmd_models, cmd_transcribe, main
from istota.skills.whisper.transcribe import format_srt, format_vtt, transcribe_audio
from tests.support.skill_cli import run_skill_main


class TestTheConfiguredModel:
    """`models.py`: one id from the settings, and never a second model."""

    def test_the_default_when_nothing_told_the_process(self, monkeypatch):
        monkeypatch.delenv(models.MODEL_VAR, raising=False)
        assert models.configured_model(models.configured_id()) is local_models.COHERE_2B

    def test_an_id_outside_the_registry_is_known_once_it_was_resolved(self, monkeypatch):
        monkeypatch.setattr(local_models, "resolved_models", lambda: {})
        with pytest.raises(models.ModelUnavailable, match="not downloaded") as refused:
            models.configured_model("org/repo/model.gguf")
        assert refused.value.reason == "not_downloaded"

    @pytest.mark.parametrize(("available", "headroom", "fits"), [
        (2.4, None, True), (1.9, None, False), (2.4, "2048", False), (2.4, "not-a-number", True),
    ])
    def test_it_fits_or_it_is_an_error(self, monkeypatch, available, headroom, fits):
        monkeypatch.setattr(local_models, "local_copy", lambda model: {"f": Path("/f")})
        monkeypatch.setattr(models, "get_available_memory_gb", lambda: available)
        if headroom is None:
            monkeypatch.delenv("RAM_HEADROOM_MB", raising=False)
        else:
            monkeypatch.setenv("RAM_HEADROOM_MB", headroom)
        if fits:
            assert models.ready_weights("cohere-2b") == (local_models.COHERE_2B, Path("/f"))
        else:
            with pytest.raises(models.ModelUnavailable, match="cohere-nano"):
                models.ready_weights("cohere-2b")

    def test_the_smallest_model_does_not_suggest_itself(self, monkeypatch):
        monkeypatch.setattr(local_models, "local_copy", lambda model: {"f": Path("/f")})
        monkeypatch.setattr(models, "get_available_memory_gb", lambda: 0.1)
        with pytest.raises(models.ModelUnavailable) as refused:
            models.ready_weights("cohere-nano")
        assert "such as" not in str(refused.value)

    def test_page_cache_counts_as_available(self):
        vm = SimpleNamespace(available=1 * 1024**3, cached=2 * 1024**3, buffers=1 * 1024**3)
        with patch("psutil.virtual_memory", return_value=vm):
            assert models.get_available_memory_gb() == 4.0

    @pytest.mark.parametrize(("settings", "said"), [
        ({"model": ""}, "[transcription] model"),
        ({"disabled": frozenset({"whisper"})}, "disabled_skills"),
        ({"installed": False}, "extra"),
        ({}, None),
    ])
    def test_when_an_install_wants_no_model(self, monkeypatch, settings, said):
        monkeypatch.setattr(models, "engine_installed", lambda: settings.get("installed", True))
        config = Config()
        config.transcription.model = settings.get("model", "cohere-2b")
        config.disabled_skills = settings.get("disabled", frozenset())
        why = models.why_not_wanted(config)
        assert why is None if said is None else said in why

    def test_a_task_gets_the_setting_and_the_model_never_sees_the_variable(self):
        config = Config()
        config.transcription.model = "cohere-nano"
        assert setup_env(SimpleNamespace(config=config)) == {models.MODEL_VAR: "cohere-nano"}
        manifest = (Path(models.__file__).parent / "skill.md").read_text().split("---")[1]
        assert '"var":"ISTOTA_TRANSCRIPTION_MODEL","from":"setup_env","proxy_only":true' in manifest


class TestTranscribeAudio:
    def test_file_not_found(self):
        result = transcribe_audio("/nonexistent/audio.wav")
        assert result["status"] == "error"
        assert "not found" in result["error"]

    def test_a_directory(self, tmp_path):
        assert "Not a regular file" in transcribe_audio(str(tmp_path))["error"]


# --- Format tests ---


class TestFormatSrt:
    def test_basic_srt(self):
        segments = [
            {"start": 0.0, "end": 2.5, "text": "Hello world"},
            {"start": 3.0, "end": 5.123, "text": "Second line"},
        ]
        result = format_srt(segments)
        lines = result.split("\n")
        assert lines[0] == "1"
        assert lines[1] == "00:00:00,000 --> 00:00:02,500"
        assert lines[2] == "Hello world"
        assert lines[3] == ""
        assert lines[4] == "2"
        assert lines[5] == "00:00:03,000 --> 00:00:05,123"
        assert lines[6] == "Second line"

    def test_hour_timestamp(self):
        segments = [{"start": 3661.5, "end": 3665.0, "text": "Late"}]
        result = format_srt(segments)
        assert "01:01:01,500 --> 01:01:05,000" in result

    def test_empty_segments(self):
        assert format_srt([]) == ""


class TestFormatVtt:
    def test_basic_vtt(self):
        segments = [
            {"start": 0.0, "end": 2.5, "text": "Hello world"},
        ]
        result = format_vtt(segments)
        lines = result.split("\n")
        assert lines[0] == "WEBVTT"
        assert lines[1] == ""
        assert lines[2] == "00:00:00.000 --> 00:00:02.500"
        assert lines[3] == "Hello world"

    def test_empty_segments(self):
        result = format_vtt([])
        assert result.startswith("WEBVTT")


# --- CLI tests ---


class TestBuildParser:
    def test_transcribe_command(self):
        args = build_parser().parse_args(["transcribe", "/path/to/audio.wav"])
        assert args.command == "transcribe"
        assert args.audio_path == "/path/to/audio.wav"
        assert args.output == "json"
        assert (args.save, args.no_segments, args.clean, args.within) == (False, False, False, None)

    def test_transcribe_with_options(self):
        args = build_parser().parse_args([
            "transcribe", "/path/to/audio.wav", "--language", "EN", "--output", "srt", "--save",
        ])
        assert (args.language, args.output, args.save) == ("en", "srt", True)

    @pytest.mark.parametrize("argv", [
        ["transcribe", "/a.wav", "--model", "org/repo/model.gguf"],
        ["download", "org/repo/model.gguf"],
    ])
    def test_a_task_cannot_choose_or_download_a_model(self, argv, capsys):
        with pytest.raises(SystemExit):
            build_parser().parse_args(argv)


def test_the_models_command_describes_the_configured_one(monkeypatch):
    monkeypatch.setenv(models.MODEL_VAR, "cohere-nano")
    monkeypatch.setattr(models, "get_available_memory_gb", lambda: 8.0)
    monkeypatch.setattr(local_models, "local_copy", lambda model: None)
    result = cmd_models(None)
    assert (result["status"], result["model"], result["downloaded"]) == ("ok", "cohere-nano", False)
    assert "not downloaded" in result["problem"]


def _args(audio_path, output="json", save=False, no_segments=False):
    return SimpleNamespace(
        audio_path=str(audio_path), language=None, output=output, save=save, no_segments=no_segments,
        clean=False, within=None,
    )


class TestTimings:
    """They take longer to work out, and a long recording has megabytes of them."""

    @pytest.mark.parametrize(("output", "no_segments", "timings"), [
        ("json", False, True), ("json", True, False), ("text", False, False), ("srt", True, True), ("vtt", False, True),
    ])
    @patch("istota.skills.whisper.cli.transcribe_audio")
    def test_when_they_are_asked_for(self, mock_transcribe, tmp_path, output, no_segments, timings):
        mock_transcribe.return_value = {"status": "ok", "model": "m", "text": "", "segments": []}
        audio = tmp_path / "test.wav"
        audio.write_bytes(b"audio")
        cmd_transcribe(_args(audio, output, no_segments=no_segments))
        assert mock_transcribe.call_args.kwargs["timings"] is timings

    @patch("istota.skills.whisper.cli.transcribe_audio")
    def test_no_subtitles_without_them(self, mock_transcribe, tmp_path):
        mock_transcribe.return_value = {"status": "ok", "model": "some-model", "text": "Hello", "segments": []}
        audio = tmp_path / "test.wav"
        audio.write_bytes(b"audio")
        result = cmd_transcribe(_args(audio, "srt"))
        assert result["status"] == "error" and "some-model: the model gives no timings" in result["error"]


class TestCmdTranscribe:
    @patch("istota.skills.whisper.cli.transcribe_audio")
    def test_json_output(self, mock_transcribe, tmp_path):
        mock_transcribe.return_value = {
            "status": "ok",
            "model": "cohere-2b",
            "language": "en",
            "duration_seconds": 5.0,
            "processing_seconds": 2.0,
            "text": "Hello",
            "segments": [{"start": 0.0, "end": 2.0, "text": "Hello", "words": []}],
        }
        (tmp_path / "test.wav").write_bytes(b"synthetic audio")
        args = _args(tmp_path / "test.wav", "json", save=False)
        result = cmd_transcribe(args)
        assert result["status"] == "ok"
        assert "segments" in result

    @patch("istota.skills.whisper.cli.transcribe_audio")
    def test_text_output(self, mock_transcribe, tmp_path):
        mock_transcribe.return_value = {
            "status": "ok",
            "text": "Hello world",
            "segments": [],
        }
        (tmp_path / "test.wav").write_bytes(b"synthetic audio")
        args = _args(tmp_path / "test.wav", "text", save=False)
        result = cmd_transcribe(args)
        assert result["status"] == "ok"

    @patch("istota.skills.whisper.cli.format_srt", return_value="1\n00:00:00,000 --> 00:00:02,000\nHello\n")
    @patch("istota.skills.whisper.cli.transcribe_audio")
    def test_srt_output(self, mock_transcribe, mock_srt, tmp_path):
        mock_transcribe.return_value = {
            "status": "ok",
            "text": "Hello",
            "segments": [{"start": 0.0, "end": 2.0, "text": "Hello", "words": []}],
        }
        (tmp_path / "test.wav").write_bytes(b"synthetic audio")
        args = _args(tmp_path / "test.wav", "srt", save=False)
        result = cmd_transcribe(args)
        assert result["status"] == "ok"
        assert "formatted_output" in result
        assert "segments" not in result

    @patch("istota.skills.whisper.cli.transcribe_audio")
    def test_save_text_output(self, mock_transcribe, tmp_path, monkeypatch):
        mock_transcribe.return_value = {
            "status": "ok",
            "text": "Hello world",
            "segments": [],
        }
        # The task's deferred directory is a write root on its own, so this
        # names one without needing a mount (ISSUE-453). Before the derived
        # destination was resolved, this call wrote to any path at all.
        monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(tmp_path))
        monkeypatch.delenv("NEXTCLOUD_MOUNT_PATH", raising=False)
        audio_path = tmp_path / "test.wav"
        audio_path.write_bytes(b"fake")
        args = _args(audio_path, "text", save=True)
        result = cmd_transcribe(args)
        assert result["saved_to"] == str(tmp_path / "test.txt")
        assert (tmp_path / "test.txt").read_text() == "Hello world"

    @patch("istota.skills.whisper.cli.transcribe_audio")
    def test_save_with_no_task_identity_is_refused(
        self, mock_transcribe, tmp_path, monkeypatch,
    ):
        """A caller with no task environment has an empty allowlist.

        `env_host_roots` reads the four variables the proxy exports per task,
        and the daemon carries none of them — so a daemon-side spawn that
        forgets to pass the task identity gets no roots, and an empty
        allowlist means refuse everything rather than permit everything. That
        rule is `resolve_in_roots`'; asserted here because `--save` is the one
        whisper path that writes.
        """
        mock_transcribe.return_value = {"status": "ok", "text": "hi", "segments": []}
        for name in (
            "ISTOTA_DEFERRED_DIR",
            "NEXTCLOUD_MOUNT_PATH",
            "ISTOTA_USER_ID",
            "ISTOTA_CONVERSATION_TOKEN",
        ):
            monkeypatch.delenv(name, raising=False)
        audio_path = tmp_path / "test.wav"
        audio_path.write_bytes(b"fake")
        args = _args(audio_path, "text", save=True)

        result = cmd_transcribe(args)

        assert result["status"] == "error"
        assert result["reason"] == "host_path_refused"
        assert not (tmp_path / "test.txt").exists()
        mock_transcribe.assert_not_called()
        # The resolver's own message, not the read-versus-write one: there is
        # no workspace here to copy anything into, so that remedy would send
        # the model round a loop it cannot leave. Nothing else asserts on the
        # text of a refusal, and this is the branch where a wrong one is
        # actively misleading.
        assert "No allowed host roots configured" in result["error"]
        assert "Copy the audio" not in result["error"]

    @patch("istota.skills.whisper.cli.transcribe_audio")
    def test_error_passthrough(self, mock_transcribe):
        mock_transcribe.return_value = {"status": "error", "error": "file not found"}
        args = _args("/nope.wav", "json", save=False)
        result = cmd_transcribe(args)
        assert result["status"] == "error"


class TestMain:
    @patch("istota.skills.whisper.cli.cmd_models")
    def test_models_command(self, mock_cmd, capsys):
        mock_cmd.return_value = {"status": "ok", "models": []}
        main(["models"])
        captured = capsys.readouterr()
        output = json.loads(captured.out)
        assert output["status"] == "ok"

    @patch("istota.skills.whisper.cli.cmd_transcribe")
    def test_transcribe_error_exits_1(self, mock_cmd):
        mock_cmd.return_value = {"status": "error", "error": "boom"}
        with pytest.raises(SystemExit) as exc_info:
            main(["transcribe", "/test.wav"])
        assert exc_info.value.code == 1


class TestTheDerivedSaveDestinations:
    """`--save` writes a name the handler derives, not one the caller passed.

    The four destinations are `Path(args.audio_path).with_suffix(...)`, and
    `audio_path` is stamped `READ` — so by the time the handler runs it is
    resolved and inside a root, and a suffix swap cannot leave its parent.
    That much is Layer 3's rule and still holds.

    What it does not settle is *writability*, which is the correction
    ISSUE-453 makes: the read roots are a wider set than the write roots, so
    "inside the root the source came from" is not "inside a root this may
    write to". The derived destination goes back through the resolver against
    `env_host_roots(writable=True)`, and the one root that costs it is
    `{mount}/Talk`.

    It also still needs `write_resolved`. A plain `open(..., "wb")` follows a
    symlink standing at the derived name, and the workspace is bound
    read-write into the sandbox, so such a link is model-plantable — the file
    would land wherever it points, written by the daemon user, with
    containment already reported as passed. The resolver refuses one as of
    its own check; `write_resolved` is what closes the window after it.

    The workspace-sourced acceptance is
    `test_each_format_writes_beside_the_resolved_audio`, which is the ordinary
    case and is where a refusal that over-reached would show up.
    """

    @pytest.fixture
    def mount(self, tmp_path, monkeypatch):
        real = tmp_path / "srv" / "shared"
        (real / "Users" / "alice").mkdir(parents=True)
        (real / "Talk").mkdir(parents=True)
        link = tmp_path / "mount"
        link.symlink_to(real, target_is_directory=True)
        monkeypatch.setenv("NEXTCLOUD_MOUNT_PATH", str(link))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.delenv("ISTOTA_DEFERRED_DIR", raising=False)
        monkeypatch.delenv("ISTOTA_CONVERSATION_TOKEN", raising=False)
        return link

    @pytest.fixture
    def audio(self, mount):
        path = mount / "Users" / "alice" / "voice.wav"
        path.write_bytes(b"RIFF")
        return path

    @pytest.fixture(autouse=True)
    def _transcription(self, monkeypatch):
        monkeypatch.setattr(
            "istota.skills.whisper.cli.transcribe_audio",
            lambda *a, **k: {
                "status": "ok",
                "text": "hello there",
                "segments": [{"start": 0.0, "end": 1.0, "text": "hello there", "words": []}],
            },
        )

    @pytest.mark.parametrize(
        ("output", "suffix"),
        [("text", ".txt"), ("srt", ".srt"), ("vtt", ".vtt"), ("json", ".json")],
    )
    def test_each_format_writes_beside_the_resolved_audio(
        self, output, suffix, mount, audio,
    ):
        from istota.skills.whisper.cli import main

        run = run_skill_main(
            main, ["transcribe", str(audio), "--output", output, "--save"],
        )

        assert run.exit_code == 0, run.stdout
        # Beside the *resolved* audio path: `mount` is a symlink, so the two
        # differ and an assertion against the argument would pass against a
        # handler that never resolved anything.
        written = audio.resolve().with_suffix(suffix)
        assert written.exists(), run.stdout
        assert written.read_bytes(), "wrote an empty file"
        assert run.envelope["saved_to"] == str(written)

    @pytest.mark.parametrize(
        ("output", "suffix"),
        [("text", ".txt"), ("srt", ".srt"), ("vtt", ".vtt"), ("json", ".json")],
    )
    def test_a_symlink_at_the_derived_name_is_refused(
        self, output, suffix, mount, audio, tmp_path,
    ):
        """A link standing at the derived name when the destination resolves.

        Caught by the resolver rather than by the open, as of ISSUE-453:
        `resolve_in_roots` refuses a symlink at the destination, and the
        destination is now resolved before the transcription runs. The
        `write_resolved` half — the link planted *after* that answer — is the
        test below.
        """
        from istota.skills.whisper.cli import main

        victim = tmp_path / "elsewhere.txt"
        victim.write_text("not yours")
        audio.resolve().with_suffix(suffix).symlink_to(victim)

        run = run_skill_main(
            main, ["transcribe", str(audio), "--output", output, "--save"],
        )

        assert victim.read_text() == "not yours"
        assert run.exit_code == 1, run.stdout
        assert run.envelope.get("status") == "error", run.stdout

    def test_a_symlink_planted_during_the_transcription_is_refused(
        self, mount, audio, tmp_path, monkeypatch,
    ):
        """The window the resolution cannot close, and why `write_resolved`.

        Resolving the destination up front answers as of the moment it looks,
        and the answer is now minutes old by the time the transcript is
        written — the workspace is bound read-write into the sandbox, so a
        link appearing in that window is model-plantable. `O_NOFOLLOW` makes
        the open fail rather than truncating whatever it points at. Without
        it this test writes `hello there` over the victim file while every
        containment check has already reported a pass.
        """
        from istota.skills.whisper import cli

        victim = tmp_path / "elsewhere.txt"
        victim.write_text("not yours")

        def _plant_then_transcribe(*args, **kwargs):
            audio.resolve().with_suffix(".txt").symlink_to(victim)
            return {"status": "ok", "text": "hello there", "segments": []}

        monkeypatch.setattr(cli, "transcribe_audio", _plant_then_transcribe)

        run = run_skill_main(
            cli.main, ["transcribe", str(audio), "--output", "text", "--save"],
        )

        assert victim.read_text() == "not yours"
        assert run.exit_code == 1, run.stdout
        assert run.envelope.get("status") == "error", run.stdout

    def test_a_talk_sourced_save_is_refused(self, mount, monkeypatch):
        """The derived write is resolved against the *writable* roots.

        `audio_path` is `READ`, which admits the task's attachment copies —
        that is where a Talk voice message is, and reading it is the point of
        the verb. The derived `--save` destination is then inside that
        directory too, a
        directory the sandbox binds read-only, so the save wrote host-side
        where the task's own tools could not (ISSUE-453). A derivation is
        contained by construction only with respect to the root its source
        came from, and a read root is not a write root.
        """
        from istota.skills.whisper.cli import main

        from istota.sandbox.host_paths import ATTACHMENTS_DIR_VAR

        # A Talk voice message is a read-only copy in the control dir (ISSUE-880).
        attachments = mount.parent / "control" / "room-attachments"
        attachments.mkdir(parents=True)
        monkeypatch.setenv(ATTACHMENTS_DIR_VAR, str(attachments))
        source = attachments / "voicemail.wav"
        source.write_bytes(b"RIFF")

        run = run_skill_main(
            main, ["transcribe", str(source), "--output", "text", "--save"],
        )

        assert run.exit_code == 1, run.stdout
        assert run.envelope.get("status") == "error", run.stdout
        assert run.envelope.get("reason") == "host_path_refused", run.stdout
        assert not source.resolve().with_suffix(".txt").exists(), (
            "refused and wrote anyway"
        )
        # The remedy is the useful half of a refusal the model reads, and it
        # is only true of this branch — hence the assertion here and the one
        # in `test_save_with_no_task_identity_is_refused` that it is absent.
        assert "Copy the audio into your workspace" in run.envelope["error"]

    def test_a_refused_save_costs_no_transcription(self, mount, monkeypatch):
        """The destination is resolved before the model is run, not after.

        Transcription is minutes of CPU on a long recording, and the refusal
        is a property of the arguments alone — it cannot become permitted by
        anything the transcription returns. Resolving after would charge the
        task the whole run and then throw the transcript away with it.
        """
        from istota.skills.whisper import cli

        calls = []
        monkeypatch.setattr(
            cli, "transcribe_audio", lambda *a, **k: calls.append(a) or {},
        )
        from istota.sandbox.host_paths import ATTACHMENTS_DIR_VAR

        # A Talk voice message is a read-only copy in the control dir (ISSUE-880).
        attachments = mount.parent / "control" / "room-attachments"
        attachments.mkdir(parents=True)
        monkeypatch.setenv(ATTACHMENTS_DIR_VAR, str(attachments))
        source = attachments / "voicemail.wav"
        source.write_bytes(b"RIFF")

        run = run_skill_main(
            cli.main, ["transcribe", str(source), "--output", "text", "--save"],
        )

        assert run.envelope.get("reason") == "host_path_refused", run.stdout
        assert calls == [], "transcribed before finding out it could not save"

    def test_a_channel_sourced_save_still_writes(self, mount, monkeypatch):
        """The control against over-refusal.

        `{mount}/Channels/{token}` is a shared directory too, and it stays in
        the write roots — the sandbox binds it read-write, so a save there is
        one the task could have made itself. What `--save` loses is the roots
        that are read-only, which is `{mount}/Talk` alone.
        """
        from istota.skills.whisper.cli import main

        token = "room123"
        monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", token)
        channel = mount / "Channels" / token
        channel.mkdir(parents=True)
        source = channel / "standup.wav"
        source.write_bytes(b"RIFF")

        run = run_skill_main(
            main, ["transcribe", str(source), "--output", "text", "--save"],
        )

        assert run.exit_code == 0, run.stdout
        written = source.resolve().with_suffix(".txt")
        assert written.exists()
        assert run.envelope["saved_to"] == str(written)
