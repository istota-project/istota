"""#1412: a new install with email holds mail it cannot check, an existing one is left alone.

`confirm_sender_match` stays `off` where a config has no key. What writes the
key is whatever turns email on: `istota setup` (terminal and web), `istota
apply` with either input format, and the web config editor.
"""

from __future__ import annotations

import asyncio
import json
import tomllib

import pytest

from istota import apply, cli, setup_wizard
from istota.apply import CheckResult
from istota.config import Config, load_config, settle_sender_match
from istota.config_editor import edits
from istota.lib import toml_write
from istota.setup_wizard import ContainerAnswers

EMAIL = {
    "enabled": True, "imap_host": "imap.example.com", "imap_user": "bot@example.com",
    "smtp_host": "smtp.example.com", "bot_email": "bot@example.com",
}
ID = "mx.example.com"


def _answers(**fields) -> ContainerAnswers:
    return ContainerAnswers(**{
        "user_id": "alice", "user_email": "alice@example.com", "hostname": "localhost:8080",
        "email_enabled": True, "imap_host": "imap.example.com", "imap_user": "bot@example.com",
        "imap_password": "pw", "smtp_host": "smtp.example.com", "bot_email": "bot@example.com",
        "claude_code_oauth_token": "token", **fields,
    })


def _email_of(a: ContainerAnswers) -> dict:
    return setup_wizard.container_config_document(a, inline_credentials=False)["email"]


class TestSetupWritesTheRule:
    def test_no_authserv_id_writes_gate(self, tmp_path):
        assert _email_of(_answers())["confirm_sender_match"] == "gate"
        path = tmp_path / "config.toml"
        path.write_text(setup_wizard.render_container_config(_answers(), inline_credentials=False))
        assert load_config(path).email.confirm_sender_match == "gate"

    def test_an_authserv_id_writes_verify(self):
        email = _email_of(_answers(authserv_id=ID))
        assert (email["authserv_id"], email["confirm_sender_match"]) == (ID, "verify")

    def test_email_off_writes_neither(self):
        assert _email_of(_answers(email_enabled=False)) == {"enabled": False}


@pytest.mark.parametrize("authserv_id,prior,prior_id,expected", [
    ("", None, "", "gate"),
    (ID, None, "", "verify"),
    ("", "off", "", "off"),
    (ID, "off", "", "verify"),
    (ID, "off", ID, "off"),
    ("", "gate", "", "gate"),
    (ID, "gate", ID, "gate"),
    ("", "verify", ID, "gate"),
    ("mx2.example.com", "verify", ID, "verify"),
])
def test_the_answer_table(authserv_id, prior, prior_id, expected):
    """The web page words the same table: `setupDraft.test.ts`."""
    a = _answers(authserv_id=authserv_id, prior_sender_match=prior, prior_authserv_id=prior_id)
    assert setup_wizard.sender_match_answer(a) == expected


def _stack(tmp_path, *, key=None, authserv_id="", email_enabled=True):
    """A stack as an older setup left it: no key unless ``key`` gives one."""
    data_dir, vm_dir = tmp_path / "data", tmp_path / "vm"
    vm_dir.mkdir()
    setup_wizard.write_container_setup(
        _answers(authserv_id=authserv_id, email_enabled=email_enabled),
        data_dir=data_dir, vm_dir=vm_dir, out=lambda _line: None,
    )
    path = data_dir / "config" / "config.toml"
    document = tomllib.loads(path.read_text())
    document["email"].pop("confirm_sender_match", None)
    if key is not None:
        document["email"]["confirm_sender_match"] = key
    path.write_text(toml_write.dumps(document))
    return data_dir, vm_dir, path


def _rerun(data_dir, vm_dir, *argv, answers=None):
    said: list[str] = []
    parser_args = cli.build_parser().parse_args([
        "setup", "--force", "--data-dir", str(data_dir), "--vm-dir", str(vm_dir),
        *(["--yes"] if answers is None else []), *argv,
    ])
    code = setup_wizard.run_container_setup(
        parser_args, input_fn=lambda _prompt: "", out=said.append, getpass_fn=lambda _prompt: "",
    )
    assert code == 0
    return "\n".join(said)


class TestARerunChangesNothingUnsaid:
    @pytest.mark.parametrize("key", [None, "off", False])
    @pytest.mark.parametrize("authserv_id", ["", ID])
    @pytest.mark.parametrize("answers", [None, "enter"])
    def test_trusting_from_is_kept_and_said(self, tmp_path, key, authserv_id, answers):
        data_dir, vm_dir, path = _stack(tmp_path, key=key, authserv_id=authserv_id)
        said = _rerun(data_dir, vm_dir, answers=answers)
        email = tomllib.loads(path.read_text())["email"]
        assert email.get("confirm_sender_match") == (None if key is None else "off")
        assert load_config(path).email.confirm_sender_match == "off"
        assert "trusted on its From: line" in said and 'confirm_sender_match = "gate"' in said

    @pytest.mark.parametrize("key", ["gate", True])
    def test_gate_is_kept(self, tmp_path, key):
        data_dir, vm_dir, path = _stack(tmp_path, key=key)
        assert "waits for your yes" in _rerun(data_dir, vm_dir)
        assert load_config(path).email.confirm_sender_match == "gate"

    @pytest.mark.parametrize("key", [None, "off", "gate"])
    def test_entering_the_id_turns_the_check_on_and_says_so(self, tmp_path, key):
        data_dir, vm_dir, path = _stack(tmp_path, key=key)
        said = _rerun(data_dir, vm_dir, "--authserv-id", ID)
        assert load_config(path).email.confirm_sender_match == "verify"
        assert f"runs when {ID}" in said

    def test_removing_the_id_leaves_gate_not_a_config_that_does_not_load(self, tmp_path):
        data_dir, vm_dir, _path = _stack(tmp_path, key="verify", authserv_id=ID)
        prior = setup_wizard.prior_answers(data_dir, vm_dir)
        a = setup_wizard.answers_from_payload({"authserv_id": ""}, base=prior)
        assert _email_of(a)["confirm_sender_match"] == "gate"

    def test_gate_beside_an_entered_id_does_not_ask_for_the_id(self, tmp_path):
        data_dir, vm_dir, _path = _stack(tmp_path, key="gate", authserv_id=ID)
        said = _rerun(data_dir, vm_dir)
        assert "set it to verify" in said and "Entering the" not in said

    def test_email_turned_on_by_a_rerun_is_a_new_use_of_it(self, tmp_path):
        data_dir, vm_dir, path = _stack(tmp_path, email_enabled=False)
        said = _rerun(
            data_dir, vm_dir, "--email", "--imap-host", "imap.example.com",
            "--imap-user", "bot@example.com",
        )
        assert load_config(path).email.confirm_sender_match == "gate"
        assert "waits for your yes" in said

    def test_a_value_the_loader_refuses_is_named(self, tmp_path):
        data_dir, vm_dir, _path = _stack(tmp_path, key="sometimes")
        with pytest.raises(setup_wizard.SetupError, match="email.confirm_sender_match"):
            setup_wizard.prior_answers(data_dir, vm_dir)

    def test_both_front_ends_write_the_same(self, tmp_path):
        for key, authserv_id in ((None, ""), ("off", ID), ("gate", ""), ("verify", ID)):
            root = tmp_path / f"{key}"
            root.mkdir()
            data_dir, vm_dir, path = _stack(root, key=key, authserv_id=authserv_id)
            prior = setup_wizard.prior_answers(data_dir, vm_dir)
            web = setup_wizard.answers_from_payload(setup_wizard.payload_from_answers(prior), base=prior)
            _rerun(data_dir, vm_dir)
            assert _email_of(web) == tomllib.loads(path.read_text())["email"]


class TestSettle:
    def test_it_leaves_an_existing_config_without_the_key(self):
        document = {"email": dict(EMAIL)}
        assert settle_sender_match(document, {"email": dict(EMAIL)}) == (document, None)

    @pytest.mark.parametrize("current", [{}, {"email": {"enabled": False}}, {"email": {"imap_host": "x"}}])
    @pytest.mark.parametrize("authserv_id,expected", [("", "gate"), (ID, "verify")])
    def test_email_turned_on_gets_a_value_and_a_note(self, current, authserv_id, expected):
        document = {"email": {**EMAIL, **({"authserv_id": authserv_id} if authserv_id else {})}}
        settled, note = settle_sender_match(document, current)
        assert settled["email"]["confirm_sender_match"] == expected
        assert "confirm_sender_match" in note
        assert "confirm_sender_match" not in document["email"], "the caller's document is not changed"

    @pytest.mark.parametrize("value", ["off", "gate", False])
    def test_a_stated_value_stands(self, value):
        document = {"email": {**EMAIL, "confirm_sender_match": value}}
        assert settle_sender_match(document, {}) == (document, None)

    def test_a_key_left_out_keeps_the_files_value(self):
        settled, note = settle_sender_match(
            {"email": dict(EMAIL)}, {"email": {**EMAIL, "confirm_sender_match": "gate"}},
        )
        assert settled["email"]["confirm_sender_match"] == "gate"
        assert '"off"' in note

    def test_verify_is_not_kept_without_its_id(self):
        settled, note = settle_sender_match(
            {"email": dict(EMAIL)},
            {"email": {**EMAIL, "authserv_id": ID, "confirm_sender_match": "verify"}},
        )
        assert settled["email"]["confirm_sender_match"] == "gate"
        assert note.startswith("authserv_id is gone") and "stays" not in note

    @pytest.mark.parametrize("before", [{}, {"confirm_sender_match": "gate"}, {"confirm_sender_match": "off"}])
    def test_a_new_id_gives_verify_as_in_setup(self, before):
        settled, note = settle_sender_match(
            {"email": {**EMAIL, "authserv_id": ID}}, {"email": {**EMAIL, **before}},
        )
        assert settled["email"]["confirm_sender_match"] == "verify"
        assert note.startswith("authserv_id is new")

    def test_turning_email_on_over_an_old_off_is_said_and_not_changed(self):
        document = {"email": {**EMAIL, "confirm_sender_match": "off"}}
        settled, note = settle_sender_match(
            document, {"email": {"enabled": False, "confirm_sender_match": "off"}},
        )
        assert settled == document
        assert 'is "off"' in note and '"gate"' in note

    @pytest.mark.parametrize("document", [{}, {"email": "yes"}, {"email": {"enabled": False}}])
    def test_no_email_is_nothing_to_settle(self, document):
        assert settle_sender_match(document, {}) == (document, None)


def _apply(monkeypatch, capsys, config_path, plan_path, *argv):
    monkeypatch.setattr("sys.argv", ["istota", "-c", str(config_path), "apply", "-f", str(plan_path), *argv])
    code = 0
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code or 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


class TestApplyAndTheRole:
    @pytest.fixture(params=["plan", "role-vars"])
    def plan(self, request, tmp_path):
        """Write one config as a plan or as the management role hands it over."""
        path = tmp_path / "plan.json"

        def write(email):
            config = {"db_path": str(tmp_path / "istota.db"), "email": email}
            document = {"config": config} if request.param == "plan" else {"istota_plan": {"config": config}}
            path.write_text(json.dumps(document))
            path.chmod(0o600)
            return path, "--input-format", request.param

        return write

    @pytest.fixture
    def config_path(self, tmp_path):
        path = tmp_path / "config" / "config.toml"
        path.parent.mkdir()
        return path

    @pytest.mark.parametrize("authserv_id", ["", ID])
    def test_a_first_config_says_what_setup_says(self, monkeypatch, capsys, plan, config_path, authserv_id):
        email = {**EMAIL, **({"authserv_id": authserv_id} if authserv_id else {})}
        path, *argv = plan(email)
        code, out, _err = _apply(monkeypatch, capsys, config_path, path, *argv, "--format", "json")
        assert code == 2, out
        written = tomllib.loads(config_path.read_text())["email"]["confirm_sender_match"]
        assert written == _email_of(_answers(authserv_id=authserv_id))["confirm_sender_match"]
        assert any("confirm_sender_match" in warning for warning in json.loads(out)["warnings"])

        code, out, _err = _apply(monkeypatch, capsys, config_path, path, *argv, "--format", "json")
        assert code == 0, "the same plan again is no change"

    def test_a_running_install_without_the_key_is_not_changed(self, monkeypatch, capsys, plan, config_path, tmp_path):
        current = {"db_path": str(tmp_path / "istota.db"), "email": dict(EMAIL)}
        config_path.write_text(toml_write.dumps(current))
        path, *argv = plan(dict(EMAIL))
        code, _out, _err = _apply(monkeypatch, capsys, config_path, path, *argv)
        assert code == 0
        assert load_config(config_path).email.confirm_sender_match == "off"


OFF_EMAIL = '[email]\nenabled = false\n'


def _preview(current, change_set, monkeypatch):
    monkeypatch.setattr("istota.config_editor.edits.running_tasks", lambda _db_path: 0)

    async def run_check(document, **_kwargs):
        return apply.collect(document) if document else CheckResult()

    return asyncio.run(edits.preview(
        current, change_set, config=Config(admin_users={"alice"}), acting_admin="alice",
        run_check=run_check, environ={},
    ))


class TestEmailTurnedOnInTheConfigEditor:
    ON = [{"op": "set", "path": ["email", key], "value": value} for key, value in EMAIL.items()]

    @pytest.mark.parametrize("current", ["", OFF_EMAIL])
    def test_it_gets_gate_in_the_diff_and_a_word_about_it(self, monkeypatch, current):
        found = _preview(current, {"ops": self.ON}, monkeypatch)
        assert found.document["email"]["confirm_sender_match"] == "gate"
        assert any('confirm_sender_match = "gate"' in line for line in found.diff)
        assert "email.confirm_sender_match" in found.risky_keys
        (warning,) = [p for p in found.warnings if p["path"] == ["email", "confirm_sender_match"]]
        assert "waits" in warning["message"] and not warning["pre_existing"]

    def test_with_the_id_it_gets_verify(self, monkeypatch):
        ops = [*self.ON, {"op": "set", "path": ["email", "authserv_id"], "value": ID}]
        assert _preview(OFF_EMAIL, {"ops": ops}, monkeypatch).document["email"]["confirm_sender_match"] == "verify"

    def test_the_whole_file_as_text_is_treated_alike(self, monkeypatch):
        found = _preview(OFF_EMAIL, {"raw": toml_write.dumps({"email": EMAIL})}, monkeypatch)
        assert found.document["email"]["confirm_sender_match"] == "gate"

    def test_off_chosen_in_the_same_change_stands(self, monkeypatch):
        ops = [*self.ON, {"op": "set", "path": ["email", "confirm_sender_match"], "value": "off"}]
        found = _preview(OFF_EMAIL, {"ops": ops}, monkeypatch)
        assert found.document["email"]["confirm_sender_match"] == "off"

    def test_another_edit_on_an_install_without_the_key_adds_nothing(self, monkeypatch):
        found = _preview(toml_write.dumps({"email": EMAIL}), {
            "ops": [{"op": "set", "path": ["email", "imap_host"], "value": "imap2.example.com"}],
        }, monkeypatch)
        assert "confirm_sender_match" not in found.document["email"]
        assert found.changed_keys == 1

    def test_what_the_host_applies_is_what_the_preview_showed(self, monkeypatch):
        found = _preview(OFF_EMAIL, {"ops": self.ON}, monkeypatch)
        assert settle_sender_match(found.document, tomllib.loads(OFF_EMAIL)) == (found.document, None)
