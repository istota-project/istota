"""Which languages a picture's text is read in (ISSUE-1522): the tags, the
installed data, the resolver, and every OCR caller going through it.

The profile field and its writers are in `test_document_languages_setting.py`.
"""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from istota import db, image_attachments, user_profiles
from istota.config import Config, I18nConfig
from istota.health import ocr as health_ocr
from istota.i18n import document_languages
from istota.i18n.document_languages import Installed, OcrLanguages, canonical, resolve
from istota.sandbox import decode_child, decode_worker
from istota.skills import transcribe
from istota.skills.transcribe import out_of_process

from .support import tesseract_packs
from .support.host_stubs import write_stub

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "docker/istota/Dockerfile"


@pytest.fixture
def config(db_path):
    return Config(db_path=db_path, i18n=I18nConfig(languages=["en", "pl", "nb"]))


@pytest.fixture
def debian(monkeypatch):
    return tesseract_packs.install(monkeypatch)


@pytest.fixture(autouse=True)
def _fresh():
    document_languages.forget_installed()
    document_languages._warned.clear()
    yield
    document_languages.forget_installed()


def _choose(config, user_id, **fields):
    user_profiles.ensure_profile(config.db_path, user_id)
    user_profiles.update_profile(config.db_path, user_id, **fields)


class TestTagsAndCodes:
    @pytest.mark.parametrize("given,code", [
        ("pl", "pol"), ("PL", "pol"), ("pt-BR", "por"), ("pt_br", "por"), ("de-AT", "deu"),
        ("en-GB", "eng"), ("he", "heb"), ("iw", "heb"), ("tl", "fil"), ("fil", "fil"),
        # A script names one of two, and the likely one stands for none.
        ("zh", "chi_sim"), ("zh-Hans", "chi_sim"), ("zh-CN", "chi_sim"),
        ("zh-Hant", "chi_tra"), ("zh-TW", "chi_tra"), ("zh-HK", "chi_tra"),
        ("sr", "srp"), ("sr-Cyrl", "srp"), ("sr-Latn", "srp_latn"), ("sr-ME", "srp_latn"),
        # The three-letter code keeps the script it is given with.
        ("srp-Latn", "srp_latn"), ("srp", "srp"), ("aze-Cyrl", "aze_cyrl"), ("uzb_Cyrl", "uzb_cyrl"),
        ("az", "aze"), ("az-Latn", "aze"), ("az-Cyrl", "aze_cyrl"),
        ("uz", "uzb"), ("uz-Latn", "uzb"), ("uz-Cyrl", "uzb_cyrl"),
        # Debian has one Norwegian, and CLDR two that name it their parent.
        ("no", "nor"), ("nb", "nor"), ("nn", "nor"), ("nn-NO", "nor"),
        # No tag, so Tesseract's own name.
        ("enm", "enm"), ("frk", "frk"), ("frm", "frm"), ("grc", "grc"),
        # Reached by name only, never by the language's tag.
        ("ja", "jpn"), ("jpn_vert", "jpn_vert"), ("es", "spa"), ("spa_old", "spa_old"),
        ("chi_sim", "chi_sim"), ("chi_sim_vert", "chi_sim_vert"),
    ])
    def test_a_tag_finds_its_code(self, given, code):
        assert Installed.of(tesseract_packs.CODES).code(canonical(given)) == code

    def test_every_installed_code_is_reached_as_written(self):
        found = Installed.of(tesseract_packs.CODES)
        reached = {found.code(canonical(code)) for code in tesseract_packs.CODES if code != "osd"}
        assert reached == set(tesseract_packs.CODES) - {"osd"}
        assert "osd" not in found.by_tag.values()

    @pytest.mark.parametrize("given", ["uz-AF", "tlh", "en-Shaw"])
    def test_a_language_or_script_without_data_finds_none(self, given):
        assert Installed.of(tesseract_packs.CODES).code(canonical(given)) == ""

    def test_the_stored_form_is_stable(self):
        for tag in Installed.of(tesseract_packs.CODES).by_tag:
            assert canonical(tag) == tag

    @pytest.mark.parametrize("value", [
        "klingonish", "xx", "pol+deu", "../pol", "/etc/passwd", "-l", "--psm 0", "pol;id", "pol eng",
        "script/Latin", "p" * 40, 5, None, ["pl"],
    ])
    def test_anything_else_is_refused(self, value):
        with pytest.raises(ValueError):
            canonical(value)

    def test_a_list_is_canonical_without_repeats_and_capped(self):
        assert document_languages.canonical_list(["PL", "pol", "", "zh-TW"]) == ["pl", "zh-Hant"]
        assert document_languages.canonical_list(None) == []
        with pytest.raises(ValueError, match="at most 3"):
            document_languages.canonical_list(["pl", "de", "cs", "uk"])
        with pytest.raises(ValueError):
            document_languages.canonical_list("pl")


class TestWhatIsInstalled:
    @pytest.fixture
    def tesseract(self, tmp_path, monkeypatch):
        """A stub on PATH, answering what ``answer`` holds and counting its calls."""
        directory = tmp_path / "bin"
        directory.mkdir()
        write_stub(directory / "tesseract", (
            "#!/bin/sh\n"
            'here="$(dirname "$0")"\n'
            'echo "$*" >> "$here/calls"\n'
            'cat "$here/answer"\n'
            'exit "$(cat "$here/status")"\n'
        ))
        monkeypatch.setenv("PATH", f"{directory}:/usr/bin:/bin")

        def answer(*codes, status=0):
            (directory / "answer").write_text(tesseract_packs.listing(*codes))
            (directory / "status").write_text(str(status))
            document_languages.forget_installed()

        return SimpleNamespace(answer=answer, calls=lambda: (directory / "calls").read_text().splitlines())

    def test_it_is_read_from_tesseract_and_kept(self, tesseract):
        tesseract.answer("eng", "osd", "pol", "script/Latin", "equ")
        assert document_languages.installed().by_tag == {"en": "eng", "pl": "pol"}
        document_languages.installed()
        assert tesseract.calls() == ["--list-langs"]

    def test_a_failure_is_no_answer_and_says_so(self, tesseract, caplog):
        tesseract.answer("eng", status=1)
        assert document_languages.installed() is None
        assert "exit 1" in caplog.text

    def test_a_missing_tesseract_is_no_answer(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PATH", str(tmp_path))
        assert document_languages.installed() is None

    def test_a_failure_is_asked_again_before_a_success_would_be(self, tesseract, monkeypatch):
        clock = {"now": 100.0}
        monkeypatch.setattr(document_languages, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
        tesseract.answer("eng", status=1)
        assert document_languages.installed() is None
        clock["now"] += document_languages._KEEP_FAILURE_SECONDS
        document_languages.installed()
        assert len(tesseract.calls()) == 2


class TestTheResolver:
    def test_nothing_chosen_is_english(self, config, debian):
        _choose(config, "alice")
        assert resolve(config, "alice") == OcrLanguages(("eng",), ("en",))

    def test_the_document_languages_in_order_then_english(self, config, debian):
        _choose(config, "alice", document_languages=["uk", "de"], language="pl")
        assert resolve(config, "alice") == OcrLanguages(("ukr", "deu", "eng"), ("uk", "de", "en"))

    def test_a_chosen_english_keeps_its_place(self, config, debian):
        _choose(config, "alice", document_languages=["en", "de"])
        assert resolve(config, "alice").codes == ("eng", "deu")

    @pytest.mark.parametrize("language,codes", [("pl", ("pol", "eng")), ("nb", ("nor", "eng")),
                                                ("en", ("eng",)), ("ja", ("eng",))])
    def test_none_chosen_follows_the_language_istota_writes(self, config, debian, language, codes):
        # Japanese is not listed under `[i18n]`, so istota writes English to that user.
        _choose(config, "alice", language=language)
        assert resolve(config, "alice").codes == codes

    def test_a_call_names_its_own(self, config, debian):
        _choose(config, "alice", document_languages=["uk"])
        assert resolve(config, "alice", ["cs"]).codes == ("ces", "eng")

    def test_another_users_choice_is_not_read(self, config, debian):
        _choose(config, "alice", document_languages=["uk"])
        _choose(config, "bob")
        assert resolve(config, "bob").codes == ("eng",)

    def test_a_missing_one_is_left_out_and_reported(self, config, monkeypatch, caplog):
        tesseract_packs.install(monkeypatch, "eng", "deu")
        _choose(config, "alice", document_languages=["uk", "de"])
        assert resolve(config, "alice") == OcrLanguages(("deu", "eng"), ("de", "en"), ("uk",))
        assert not caplog.records
        for _ in range(2):
            assert document_languages.codes_for(config, "alice") == ("deu", "eng")
        assert [r.getMessage() for r in caplog.records] == [
            "Tesseract has no data for uk, a document language of alice",
        ]

    def test_none_of_them_installed_is_english(self, config, monkeypatch):
        tesseract_packs.install(monkeypatch, "eng")
        _choose(config, "alice", document_languages=["uk", "de"])
        assert resolve(config, "alice").codes == ("eng",)

    def test_without_a_listing_tesseract_gets_no_argument(self, config, monkeypatch):
        tesseract_packs.missing(monkeypatch)
        _choose(config, "alice", document_languages=["uk"])
        assert resolve(config, "alice") == OcrLanguages((), ("en",), ("uk",))

    @pytest.mark.parametrize("stored", ['["pl"', '"pl"', "[1]", '["klingonish", "../x"]'])
    def test_an_unreadable_row_is_english(self, config, debian, stored):
        _choose(config, "alice")
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE user_profiles SET document_languages = ?", (stored,))
        assert resolve(config, "alice").codes == ("eng",)

    def test_a_hand_edited_long_list_is_cut(self, config, debian):
        _choose(config, "alice")
        with db.get_db(config.db_path) as conn:
            conn.execute("""UPDATE user_profiles SET document_languages = '["pl","de","cs","uk"]'""")
        assert resolve(config, "alice").codes == ("pol", "deu", "ces", "eng")

    def test_no_config_and_no_database_are_english(self, tmp_path, debian):
        assert resolve(None, "alice").codes == ("eng",)
        assert resolve(Config(db_path=tmp_path / "absent.db"), "alice").codes == ("eng",)
        assert not (tmp_path / "absent.db").exists()


class TestTheDecodeChild:
    @pytest.mark.parametrize("codes,argument", [
        (None, None), ([], None), (["eng"], "eng"), (["pol", "eng"], "pol+eng"),
        (["chi_sim", "srp_latn", "deu", "eng"], "chi_sim+srp_latn+deu+eng"),
    ])
    def test_the_argument_is_the_codes_in_order(self, codes, argument):
        assert decode_child._language_argument(codes) == argument

    @pytest.mark.parametrize("codes", [
        "pol", ["-l"], ["--psm"], ["pol+eng"], ["../pol"], ["script/Latin"], ["pol eng"], ["pol\n"],
        ["p" * 33], [""], [5], ["pol", None], ["a1", "a2", "a3", "a4", "a5"], {"pol": 1}, 7, "",
    ])
    def test_anything_but_a_name_is_refused(self, codes):
        with pytest.raises(decode_child.Refused) as refused:
            decode_child._language_argument(codes)
        assert refused.value.error == "request"

    def test_a_refused_list_never_reaches_tesseract(self, monkeypatch):
        pytest.importorskip("pytesseract")
        monkeypatch.setattr(decode_child, "_open", lambda data: pytest.fail("opened"))
        answer = decode_child.serve(
            "ocr", decode_child.pack({"words": False, "languages": ["--tessdata-dir=/tmp"]}, b"x"),
        )
        assert decode_child.unpack(answer)[0]["error"] == "request"

    def test_the_parents_codes_fit_the_childs_rule(self):
        for code in tesseract_packs.CODES:
            assert decode_child.LANGUAGE_CODE.fullmatch(code)
        assert decode_child.LANGUAGE_CODE.pattern == document_languages._CODE.pattern
        assert decode_child.MAX_LANGUAGE_CODES == document_languages.MAX_LANGUAGES + 1


@pytest.fixture
def asked(monkeypatch):
    """The parameters each decode was asked with; every read answers one word."""
    calls = []

    def decode(op, source, params, **kwargs):
        if op == "ocr":
            calls.append(params)
            return decode_worker.Answer({"text": "word", "confidence": 0.9, "word_count": 1}, [])
        return real(op, source, params, **kwargs)

    real = decode_worker.decode
    monkeypatch.setattr(decode_worker, "decode", decode)
    return calls


@pytest.fixture
def picture(tmp_path):
    from PIL import Image

    path = tmp_path / "letter.png"
    Image.new("RGB", (60, 40), "white").save(path)
    return path


class TestEveryCaller:
    def test_an_attachment_is_read_in_the_languages_of_who_the_task_runs_as(
        self, config, debian, asked, picture, tmp_path,
    ):
        _choose(config, "alice", document_languages=["uk"])
        _choose(config, "bob", language="pl")
        for user_id in ("alice", "bob"):
            image_attachments.prepare_image_attachments(
                [str(picture)], tmp_path / user_id, 7, config=config, user_id=user_id,
            )
        assert [call["languages"] for call in asked] == [["ukr", "eng"], ["pol", "eng"]]

    def test_the_task_hands_its_user_to_the_attachment_pass(self):
        from istota import executor

        from .support.drift import source_of

        call = source_of(executor.execute_task).split("prepare_image_attachments(")[1]
        assert "user_id=task.user_id" in call[: call.index("if image_prep")]

    def test_a_health_document_is_read_the_same_way(self, config, debian, asked, picture):
        _choose(config, "alice", document_languages=["de"])
        assert health_ocr._ocr_image(picture, config, "alice") == "word"
        assert asked[0]["languages"] == ["deu", "eng"]

    def test_the_health_module_passes_its_user(self, monkeypatch, tmp_path):
        seen = []
        monkeypatch.setattr(health_ocr, "_ocr_image", lambda path, config, user_id: seen.append(user_id) or "x")
        panel = SimpleNamespace(source_mime="image/png")
        health_ocr._extract_text_from(tmp_path / "scan.png", panel, None, "alice")
        assert seen == ["alice"]


class TestTheOcrCommand:
    @pytest.fixture
    def run(self, config, debian, asked, picture, monkeypatch):
        monkeypatch.setattr(transcribe, "_load_config", lambda: config)
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.delenv("ISTOTA_TASK_ID", raising=False)
        _choose(config, "alice", document_languages=["uk"])

        def ocr(*arguments):
            args = transcribe.build_parser().parse_args(["ocr", str(picture), *arguments])
            return transcribe.cmd_ocr(args)

        return ocr

    def test_it_reads_in_the_users_languages_and_says_which(self, run, asked):
        result = run()
        assert asked[0]["languages"] == ["ukr", "eng"]
        assert result["languages"] == ["uk", "en"] and "languages_not_installed" not in result

    def test_lang_replaces_them_for_the_one_call(self, run, asked):
        assert run("--lang", "de,PL")["languages"] == ["de", "pl", "en"]
        run()
        assert [call["languages"] for call in asked] == [["deu", "pol", "eng"], ["ukr", "eng"]]

    def test_a_language_with_no_data_is_named_and_english_read(self, run, asked, monkeypatch):
        tesseract_packs.install(monkeypatch, "eng", "deu")
        result = run("--lang", "uk")
        assert result["status"] == "ok"
        assert (result["languages"], result["languages_not_installed"]) == (["en"], ["uk"])
        assert asked[0]["languages"] == ["eng"]

    @pytest.mark.parametrize("value", ["klingonish", "xyz", "de,xx", "--psm", "pol+deu", "../pol"])
    def test_an_unknown_one_is_an_error_that_lists_what_there_is(self, run, asked, value):
        result = run(f"--lang={value}")
        assert result["status"] == "error" and not asked
        assert "unknown language" in result["error"] and "de, dv, dz, el, en" in result["error"]

    @pytest.mark.parametrize("value,said", [("", "no language"), (" , ", "no language"), ("de,pl,cs,uk", "at most 3")])
    def test_none_and_too_many_are_errors(self, run, asked, value, said):
        result = run(f"--lang={value}")
        assert result["status"] == "error" and said in result["error"] and not asked

    @pytest.mark.parametrize("own", [True, False])
    def test_somebody_elses_turn_is_not_told_the_users_choice(self, run, monkeypatch, asked, own):
        monkeypatch.setenv("ISTOTA_TASK_ID", "7")
        monkeypatch.setattr(transcribe, "calling_turn_passes", lambda user_id, config: own)
        result = run()
        assert asked[0]["languages"] == ["ukr", "eng"]
        assert ("languages" in result) is own
        # What the call itself named is the caller's own.
        assert run("--lang", "de")["languages"] == ["de", "en"]

    def test_a_missing_choice_is_not_told_there_either(self, run, monkeypatch, capfd):
        tesseract_packs.install(monkeypatch, "eng")
        monkeypatch.setenv("ISTOTA_TASK_ID", "7")
        monkeypatch.setattr(transcribe, "calling_turn_passes", lambda user_id, config: False)
        assert "languages_not_installed" not in run()
        assert "uk" not in "".join(capfd.readouterr())

    def test_the_turn_check_reads_the_real_task(self, run, config, monkeypatch):
        monkeypatch.setenv("ISTOTA_DB_PATH", str(config.db_path))
        with db.get_db(config.db_path) as conn:
            task_id = db.create_task(conn, prompt="read this", user_id="alice", source_type="cli")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        assert run()["languages"] == ["uk", "en"]
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id + 1))
        assert "languages" not in run()


class TestTheParametersSent:
    def test_no_languages_is_tesseracts_default(self, asked, picture):
        out_of_process.ocr_image_out_of_process(str(picture))
        out_of_process.ocr_text(str(picture), 10)
        assert [call["languages"] for call in asked] == [[], []]


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract is not installed")
def test_english_reads_the_same_named_or_not(tmp_path):
    from PIL import Image, ImageDraw, ImageFont

    path = tmp_path / "shot.png"
    shot = Image.new("RGB", (900, 120), "white")
    ImageDraw.Draw(shot).text((30, 20), "Account 12345", fill="black", font=ImageFont.load_default(size=60))
    shot.save(path)
    unnamed = out_of_process.ocr_image_out_of_process(str(path))
    assert unnamed["text"] == "Account 12345"
    assert out_of_process.ocr_image_out_of_process(str(path), languages=("eng",)) == unnamed


class TestNoLanguageIsNamed:
    MODULES = (
        "i18n/document_languages.py", "lib/ocr_leaf.py", "sandbox/decode_child.py",
        "skills/transcribe/__init__.py", "skills/transcribe/out_of_process.py",
    )
    NAMES = (set(tesseract_packs.CODES) | {
        tag for tag in Installed.of(tesseract_packs.CODES).by_tag
    }) - {"en", "eng", "osd"}

    @pytest.mark.parametrize("module", MODULES)
    def test_no_code_or_tag_but_english_is_in_the_code(self, module):
        tree = ast.parse((ROOT / "src/istota" / module).read_text())
        strings = [node.value for node in ast.walk(tree)
                   if isinstance(node, ast.Constant) and isinstance(node.value, str)]
        assert strings
        assert not self.NAMES & {part for text in strings for part in re.split(r"[+,\s]+", text) if text == part}

    def test_the_image_takes_the_packages_from_apt(self):
        text = DOCKERFILE.read_text()
        named = set(re.findall(r"tesseract-ocr-([a-z(][a-z|.*()-]*)", text))
        assert named == {"(all|script-.*)"}

    def test_the_build_installs_every_language_and_no_script_or_all(self, tmp_path):
        line = next(li for li in DOCKERFILE.read_text().splitlines() if "tesseract_packs=" in li)
        command = line.strip().removeprefix("&& ").removesuffix("\\").strip()
        packages = [f"tesseract-ocr-{code.replace('_', '-')}" for code in tesseract_packs.CODES]
        others = ["tesseract-ocr-all", "tesseract-ocr-script-latn", "tesseract-ocr-script-hans-vert"]
        write_stub(tmp_path / "apt-cache", (
            '#!/bin/sh\n[ "$*" = "pkgnames tesseract-ocr-" ] || exit 9\ncat "$(dirname "$0")/names"\n'
        ))

        def build(names):
            (tmp_path / "names").write_text("".join(f"{name}\n" for name in names))
            return subprocess.run(
                ["sh", "-c", f"set -eu; {command} && printf '%s\\n' ${{tesseract_packs}}"],
                capture_output=True, text=True, env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
            )

        built = build(sorted([*packages, *others]))
        assert built.returncode == 0, built.stderr
        assert sorted(built.stdout.split()) == sorted(packages)
        # Nothing found stops the build rather than leaving English alone in the image.
        assert build(others).returncode != 0

    def test_the_install_step_takes_the_list(self):
        assert re.search(r"^\s+tesseract-ocr \$\{tesseract_packs\} \\$", DOCKERFILE.read_text(), re.M)


def test_an_attachment_pass_logs_a_language_it_had_to_drop(
    config, monkeypatch, caplog, picture, asked, tmp_path,
):
    tesseract_packs.install(monkeypatch, "eng")
    _choose(config, "alice", document_languages=["uk"])
    image_attachments.prepare_image_attachments(
        [str(picture)], tmp_path / "out", 7, config=config, user_id="alice",
    )
    assert "no data for uk, a document language of alice" in caplog.text
