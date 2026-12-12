"""Tests for the money skill (in-process facade over the vendored money package)."""

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def _argparse_refusal(argv: list[str]) -> str:
    """The skill parser's own stderr for an argv it refuses.

    Asserting only on the exit code would be vacuous: argparse answers 2 for a
    subcommand that does not exist at all, so a test written that way passes
    before the verb is built. The caller matches on the message instead.
    """
    import io
    from contextlib import redirect_stderr

    from istota.skills.money import build_parser

    err = io.StringIO()
    with redirect_stderr(err), pytest.raises(SystemExit) as exc:
        build_parser().parse_args(argv)
    assert exc.value.code == 2
    return err.getvalue()


def _empty_skills_dir(tmp_path):
    d = tmp_path / "_empty_skills"
    d.mkdir(exist_ok=True)
    return d


class TestMoneySkillManifest:
    """skill.md loads as a keyword-only skill after the modules refactor."""

    def test_load_skill(self, tmp_path):
        from istota.skills._loader import load_skill_index

        index = load_skill_index(skills_dir=_empty_skills_dir(tmp_path))
        assert "money" in index
        meta = index["money"]
        assert meta.cli is True
        # Module-shaped skills no longer carry resource_types; selection is
        # keyword-only and execution is gated by is_module_enabled.
        assert meta.resource_types == []
        assert "accounting" in meta.keywords

    def test_not_eager_selected_but_in_menu(self, tmp_path):
        # money is a menu skill now (single-axis model): keyword no longer
        # eager-selects it; it's surfaced in the on-demand catalogue instead.
        from istota.skills._loader import (
            eligible_skill_names, load_skill_index, select_skills,
        )

        index = load_skill_index(skills_dir=_empty_skills_dir(tmp_path))
        selected = select_skills(
            prompt="check my balances",
            source_type="talk",
            user_resource_types=set(),
            skill_index=index,
        )
        assert "money" not in selected
        menu = eligible_skill_names(index, exclude=set(selected))
        assert "money" in menu

    def test_not_selected_without_keyword(self, tmp_path):
        from istota.skills._loader import load_skill_index, select_skills

        index = load_skill_index(skills_dir=_empty_skills_dir(tmp_path))
        selected = select_skills(
            prompt="hello there",
            source_type="talk",
            user_resource_types=set(),
            skill_index=index,
        )
        assert "money" not in selected

    def test_env_specs(self, tmp_path):
        """MONEY_USER plus the Monarch cookie pair (the only credential we
        store post-cookie-auth refactor)."""
        from istota.skills._loader import load_skill_index

        index = load_skill_index(skills_dir=_empty_skills_dir(tmp_path))
        meta = index["money"]
        env_vars = {spec.var for spec in meta.env_specs}
        assert env_vars == {
            "MONEY_USER",
            "MONARCH_SESSION_ID",
            "MONARCH_CSRFTOKEN",
        }
        sensitive = {s.var for s in meta.env_specs if s.sensitive}
        assert sensitive == {
            "MONARCH_SESSION_ID",
            "MONARCH_CSRFTOKEN",
        }


class TestRunInProcess:
    """The _run helper resolves UserContext in-process and invokes money.cli.cli."""

    def _patch_resolver(self, user_ctx=None):
        """Patch load_config + resolve_for_user to return a UserContext stub."""
        from contextlib import ExitStack
        from unittest.mock import patch

        stack = ExitStack()
        stack.enter_context(patch("istota.config.load_config", return_value=MagicMock()))
        stack.enter_context(patch(
            "istota.money.resolve_for_user",
            return_value=user_ctx or MagicMock(),
        ))
        return stack

    def test_run_returns_parsed_json(self):
        from istota.skills.money import _run

        fake_result = MagicMock()
        fake_result.exception = None
        fake_result.exit_code = 0
        fake_result.stdout = '{"status": "ok", "data": [1, 2]}\n'
        fake_result.stderr = ""

        with patch.dict(os.environ, {"MONEY_USER": "alice"}, clear=True), \
             self._patch_resolver(), \
             patch("click.testing.CliRunner") as MockRunner:
            MockRunner.return_value.invoke.return_value = fake_result
            result = _run(["list"])

        assert result == {"status": "ok", "data": [1, 2]}
        invoke_args = MockRunner.return_value.invoke.call_args
        passed_args = invoke_args[0][1]
        # User key flows through as -u
        assert passed_args[:2] == ["-u", "alice"]
        assert passed_args[-1] == "list"
        # Pre-built Context injected via obj=
        assert "obj" in invoke_args.kwargs

    def test_run_errors_when_user_not_set(self):
        from istota.skills.money import _run

        with patch.dict(os.environ, {}, clear=True):
            result = _run(["list"])

        assert result["status"] == "error"
        assert "MONEY_USER" in result["error"]

    def test_main_exits_nonzero_on_error_envelope(self):
        """The scheduler relies on a non-zero exit to detect failure. Without
        this, run-scheduled errors (broken Monarch credentials, missing config,
        etc.) silently report status=completed."""
        from istota.skills.money import main

        with patch.dict(os.environ, {}, clear=True):
            with pytest.raises(SystemExit) as exc_info:
                main(["list"])

        assert exc_info.value.code == 1

    def test_run_errors_when_user_not_resolved(self):
        from istota.skills.money import _run
        from istota.money import UserNotFoundError

        with patch.dict(os.environ, {"MONEY_USER": "alice"}, clear=True), \
             patch("istota.config.load_config", return_value=MagicMock()), \
             patch(
                 "istota.money.resolve_for_user",
                 side_effect=UserNotFoundError("no money for alice"),
             ):
            result = _run(["list"])

        assert result["status"] == "error"
        assert "no money for alice" in result["error"]

    def test_run_returns_error_on_nonzero_exit(self):
        from istota.skills.money import _run

        fake_result = MagicMock()
        fake_result.exception = None
        fake_result.exit_code = 2
        fake_result.stdout = "boom\n"
        fake_result.stderr = ""

        with patch.dict(os.environ, {"MONEY_USER": "alice"}, clear=True), \
             self._patch_resolver(), \
             patch("click.testing.CliRunner") as MockRunner:
            MockRunner.return_value.invoke.return_value = fake_result
            result = _run(["list"])

        assert result["status"] == "error"
        assert "boom" in result["error"]

    def test_run_returns_error_on_exception(self):
        from istota.skills.money import _run

        fake_result = MagicMock()
        fake_result.exception = RuntimeError("kaboom")
        fake_result.exit_code = 1
        fake_result.stdout = ""
        fake_result.stderr = ""

        with patch.dict(os.environ, {"MONEY_USER": "alice"}, clear=True), \
             self._patch_resolver(), \
             patch("click.testing.CliRunner") as MockRunner:
            MockRunner.return_value.invoke.return_value = fake_result
            result = _run(["list"])

        assert result["status"] == "error"
        assert "kaboom" in result["error"]

    def test_run_returns_error_on_invalid_json(self):
        from istota.skills.money import _run

        fake_result = MagicMock()
        fake_result.exception = None
        fake_result.exit_code = 0
        fake_result.stdout = "not json"
        fake_result.stderr = ""

        with patch.dict(os.environ, {"MONEY_USER": "alice"}, clear=True), \
             self._patch_resolver(), \
             patch("click.testing.CliRunner") as MockRunner:
            MockRunner.return_value.invoke.return_value = fake_result
            result = _run(["list"])

        assert result["status"] == "error"
        assert "invalid JSON" in result["error"]

    def test_run_threads_user_secrets_into_context(self):
        """Without this, scheduler-driven sync-monarch runs with no credentials."""
        from istota.skills.money import _run

        fake_result = MagicMock()
        fake_result.exception = None
        fake_result.exit_code = 0
        fake_result.stdout = '{"status": "ok"}'
        fake_result.stderr = ""

        secrets = {"monarch": {"session_id": "sid-abc", "csrftoken": "csrf-abc"}}

        with patch.dict(os.environ, {"MONEY_USER": "alice"}, clear=True), \
             self._patch_resolver(), \
             patch("istota.money.load_user_secrets", return_value=secrets), \
             patch("click.testing.CliRunner") as MockRunner:
            MockRunner.return_value.invoke.return_value = fake_result
            _run(["sync-monarch"])

        invoke_kwargs = MockRunner.return_value.invoke.call_args.kwargs
        passed_obj = invoke_kwargs["obj"]
        assert passed_obj.secrets == secrets


class TestRunKeepsStderrOutOfTheEnvelope:
    """ISSUE-1006: a line on stderr during a command is not part of its JSON.

    Click 8.2's `Result.output` interleaves stdout and stderr, and `CliRunner`
    swaps `sys.stderr` for the invocation, so the auto-match warning a sync
    logs landed ahead of the envelope and the facade reported a successful
    sync as invalid JSON. Real runner, real money CLI; only the user is stubbed.
    """

    WARNING = "auto-match: skipping entity Example: Payment detection ledger has errors"

    def _run_list(self, tmp_path, ledgers):
        import sys

        from istota.money.cli import UserContext
        from istota.skills.money import _run

        user_ctx = UserContext(data_dir=tmp_path, ledgers=ledgers)

        def warn_then_continue(ctx):
            print(self.WARNING, file=sys.stderr)

        with patch.dict(os.environ, {"MONEY_USER": "alice"}, clear=True), \
             patch(
                 "istota.skills.money._resolve_context",
                 return_value=("alice", MagicMock(), user_ctx, None),
             ), \
             patch("istota.money.load_user_secrets", return_value=None), \
             patch("istota.money.cli._require_active_user", side_effect=warn_then_continue):
            return _run(["list"])

    def test_success_envelope_survives_a_stderr_line(self, tmp_path, capsys):
        ledger = {"name": "main", "path": tmp_path / "main.beancount"}
        result = self._run_list(tmp_path, [ledger])

        assert result["status"] == "ok", result
        assert result["ledger_count"] == 1
        assert self.WARNING in capsys.readouterr().err

    def test_error_envelope_survives_a_stderr_line(self, tmp_path, capsys):
        result = self._run_list(tmp_path, [])

        assert result == {"status": "error", "error": "No ledgers configured"}
        assert self.WARNING in capsys.readouterr().err

    def test_operator_cli_keeps_stdout_to_the_json(self, tmp_path, capsys):
        """`istota money list | jq` read the same interleaved stream."""
        import json
        import sys
        from types import SimpleNamespace

        from istota import cli_money
        from istota.money.cli import UserContext

        user_ctx = UserContext(
            data_dir=tmp_path,
            ledgers=[{"name": "main", "path": tmp_path / "main.beancount"}],
        )

        def warn_then_continue(ctx):
            print(self.WARNING, file=sys.stderr)

        with patch.object(cli_money, "_load_user_ctx", return_value=user_ctx), \
             patch("istota.money.load_user_secrets", return_value=None), \
             patch("istota.money.cli._require_active_user", side_effect=warn_then_continue):
            code = cli_money._invoke_money_cli(SimpleNamespace(db_path=None), "alice", ["list"])

        captured = capsys.readouterr()
        assert code == 0
        assert json.loads(captured.out)["ledger_count"] == 1
        assert self.WARNING in captured.err


class TestCommandDispatch:
    """End-to-end: each cmd_X composes args and routes through _run."""

    @pytest.fixture
    def captured(self):
        captured = []

        def fake_run(args):
            if args[:2] == ["portfolio", "import"]:
                assert Path(args[2]).read_text() == "symbol,quantity\nVTI,10\n"
            captured.append(args)
            return {"status": "ok"}

        with patch("istota.skills.money._run", side_effect=fake_run):
            yield captured

    @pytest.fixture
    def positions_csv(self, tmp_path, monkeypatch):
        """A CSV where `portfolio import` is allowed to read one.

        `file` is stamped `READ` (ISSUE-447): the CLI runs host-side with the
        daemon's filesystem view, so the path is resolved against the roots
        the environment names before any dispatch. The value the handler
        splices into the moneyman argv is therefore the *resolved* path.
        """
        workspace = tmp_path / "mount" / "Users" / "alice"
        workspace.mkdir(parents=True)
        monkeypatch.setenv("NEXTCLOUD_MOUNT_PATH", str(tmp_path / "mount"))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        path = workspace / "pos.csv"
        path.write_text("symbol,quantity\nVTI,10\n")
        return path

    def test_list(self, captured):
        from istota.skills.money import main

        main(["list"])
        assert captured[-1] == ["list"]

    def test_balances_with_filters(self, captured):
        from istota.skills.money import main

        main(["balances", "--ledger", "personal", "--account", "Expenses:Food"])
        args = captured[-1]
        assert args[0] == "balances"
        assert "--ledger" in args and "personal" in args
        assert "--account" in args and "Expenses:Food" in args

    def test_invoice_void_with_force(self, captured):
        from istota.skills.money import main

        main(["invoice", "void", "INV-000001", "--force", "--delete-pdf"])
        args = captured[-1]
        assert args[:3] == ["invoice", "void", "INV-000001"]
        assert "--force" in args
        assert "--delete-pdf" in args

    def test_invoice_void_passes_reason_and_replacements(self, captured):
        from istota.skills.money import main

        main(["invoice", "void", "INV-000001", "--reason", "split in two",
              "--replaced-by", "INV-000002,INV-000003"])
        args = captured[-1]
        assert args[args.index("--reason") + 1] == "split in two"
        assert args[args.index("--replaced-by") + 1] == "INV-000002,INV-000003"

    def test_invoice_generate_passes_each_entry(self, captured):
        from istota.skills.money import main

        main(["invoice", "generate", "--entry", "u1", "--entry", "u2", "--dry-run"])
        assert captured[-1] == [
            "invoice", "generate", "--entry", "u1", "--entry", "u2", "--dry-run",
        ]

    def test_invoice_list_active(self, captured):
        from istota.skills.money import main

        main(["invoice", "list", "--active"])
        assert captured[-1] == ["invoice", "list", "--active"]

    def test_invoice_unpaid(self, captured):
        from istota.skills.money import main

        main(["invoice", "unpaid", "INV-000001"])
        assert captured[-1] == ["invoice", "unpaid", "INV-000001"]

    def test_work_add(self, captured):
        from istota.skills.money import main

        main([
            "work", "add",
            "--date", "2026-02-01",
            "--client", "acme",
            "--service", "dev",
            "--qty", "4",
        ])
        args = captured[-1]
        assert args[:2] == ["work", "add"]
        assert "--date" in args and "2026-02-01" in args
        # --qty is parsed as float by argparse; str(4.0) -> "4.0"
        assert "--qty" in args and "4.0" in args

    def test_work_add_passes_separate(self, captured):
        from istota.skills.money import main

        main(["work", "add", "--date", "2026-02-01", "--client", "acme",
              "--service", "dev", "--separate"])
        assert captured[-1][-1] == "--separate"

        main(["work", "add", "--date", "2026-02-01", "--client", "acme", "--service", "dev"])
        assert not {"--separate", "--no-separate"} & set(captured[-1])

    def test_work_update_passes_separate_either_way(self, captured):
        from istota.skills.money import main

        main(["work", "update", "5", "--separate"])
        assert captured[-1] == ["work", "update", "5", "--separate"]
        main(["work", "update", "5", "--no-separate"])
        assert captured[-1] == ["work", "update", "5", "--no-separate"]
        main(["work", "update", "5", "--qty", "2"])
        assert not {"--separate", "--no-separate"} & set(captured[-1])

    def test_unknown_command_exits(self):
        from istota.skills.money import main

        with pytest.raises(SystemExit):
            main(["nonexistent-command"])

    def test_sync_monarch_defaults_to_matching_invoices(self, captured):
        """ISSUE-083: matching is on unless the caller opts out."""
        from istota.skills.money import main

        main(["sync-monarch"])
        assert captured[-1] == ["sync-monarch"]

    def test_sync_monarch_invoice_matching_flags(self, captured):
        from istota.skills.money import main

        main(["sync-monarch", "--no-match-invoices", "--tolerance", "5"])
        args = captured[-1]
        assert args[0] == "sync-monarch"
        assert "--no-match-invoices" in args
        assert "--tolerance" in args and "5.0" in args

    def test_run_scheduled_invoice_matching_flags(self, captured):
        """The cron path needs its own off switch; --skip-monarch is not one."""
        from istota.skills.money import main

        main(["run-scheduled", "--no-match-invoices", "--tolerance", "5"])
        args = captured[-1]
        assert args[0] == "run-scheduled"
        assert "--skip-monarch" not in args
        assert "--no-match-invoices" in args
        assert "--tolerance" in args and "5.0" in args

    def test_portfolio_import(self, captured, positions_csv):
        from istota.skills.money import main

        main(["portfolio", "import", str(positions_csv), "--source",
              "fidelity-positions-csv", "--dry-run"])
        args = captured[-1]
        assert args[:2] == ["portfolio", "import"]
        assert Path(args[2]).name == positions_csv.name
        assert Path(args[2]) != positions_csv.resolve()
        assert not Path(args[2]).exists()
        # A string, not a `Path`: `_run` splices it into a `CliRunner` argv,
        # which takes a sequence of strings.
        assert isinstance(args[2], str)
        assert "--source" in args and "fidelity-positions-csv" in args
        assert "--dry-run" in args

    def test_portfolio_import_replace(self, captured, positions_csv):
        from istota.skills.money import main

        main(["portfolio", "import", str(positions_csv), "--replace", "3"])
        args = captured[-1]
        assert "--replace" in args and "3" in args

    def test_portfolio_import_refuses_a_path_outside_the_workspace(
        self, captured, positions_csv, tmp_path,
    ):
        from istota.skills.money import main

        outside = tmp_path / "elsewhere.csv"
        outside.write_text("symbol,quantity\nVTI,10\n")
        with pytest.raises(SystemExit) as exc:
            main(["portfolio", "import", str(outside)])
        assert exc.value.code == 1
        assert captured == []

    def test_portfolio_autoclass(self, captured):
        from istota.skills.money import main

        main(["portfolio", "autoclass"])
        assert captured[-1] == ["portfolio", "autoclass"]

    def test_portfolio_summary_with_group(self, captured):
        from istota.skills.money import main

        main(["portfolio", "summary", "--snapshot", "5", "--group", "Carol"])
        args = captured[-1]
        assert args[:2] == ["portfolio", "summary"]
        assert "--snapshot" in args and "5" in args
        assert "--group" in args and "Carol" in args

    def test_portfolio_history_grouped(self, captured):
        from istota.skills.money import main

        main(["portfolio", "history", "--group-by", "asset_class"])
        args = captured[-1]
        assert "--group-by" in args and "asset_class" in args

    def test_portfolio_diff_and_symbol(self, captured):
        from istota.skills.money import main

        main(["portfolio", "diff", "1", "2"])
        assert captured[-1] == ["portfolio", "diff", "1", "2"]
        main(["portfolio", "symbol", "VTI"])
        assert captured[-1] == ["portfolio", "symbol", "VTI"]

    def test_portfolio_delete_snapshot_confirmed(self, captured):
        from istota.skills.money import main

        main(["portfolio", "delete-snapshot", "7", "--confirmed"])
        args = captured[-1]
        assert args[:3] == ["portfolio", "delete-snapshot", "7"]
        assert "--confirmed" in args

    def test_portfolio_accounts_mutations(self, captured):
        from istota.skills.money import main

        main(["portfolio", "accounts", "--set-group", "3", "Carol"])
        args = captured[-1]
        assert args[:2] == ["portfolio", "accounts"]
        assert "--set-group" in args and "3" in args and "Carol" in args
        main(["portfolio", "accounts", "--exclude", "4"])
        args = captured[-1]
        assert "--exclude" in args and "4" in args

    def test_portfolio_classify(self, captured):
        from istota.skills.money import main

        main(["portfolio", "classify", "GOOG", "--asset-class", "Stocks",
              "--sub-class", "Technology", "--geography", "US"])
        args = captured[-1]
        assert args[:3] == ["portfolio", "classify", "GOOG"]
        assert "--asset-class" in args and "Stocks" in args
        main(["portfolio", "unclassify", "GOOG"])
        assert captured[-1] == ["portfolio", "unclassify", "GOOG"]

    def test_portfolio_classifications(self, captured):
        from istota.skills.money import main

        main(["portfolio", "classifications"])
        assert captured[-1] == ["portfolio", "classifications"]


class TestExecutorIntegration:
    """The in-process skill needs neither an API-key proxy var nor a network host."""

    def _idx(self):
        from istota.skills._loader import load_skill_index
        from pathlib import Path
        return load_skill_index(Path("config/skills"), bundled_dir=None)

    def test_no_money_api_key_in_proxy_vars(self):
        from istota.executor import derive_credential_set

        creds = derive_credential_set(self._idx())
        # Legacy out-of-process names that used to live here.
        assert "MONEYMAN_API_KEY" not in creds
        assert "MONEY_API_KEY" not in creds

    def test_no_money_api_key_in_credential_skill_map(self):
        from istota.executor import derive_skill_credential_map

        idx = self._idx()
        result = derive_skill_credential_map(list(idx.keys()), idx)
        for creds in result.values():
            assert "MONEYMAN_API_KEY" not in creds
            assert "MONEY_API_KEY" not in creds




class TestMoneyLoaderEnvFirst:
    """Phase 1.2 — money loader reads env vars before consulting secrets_store.

    Pinned because Phase 1.4 strips ISTOTA_SECRET_KEY from subprocess env;
    once that lands the secrets_store fallback returns None silently and
    cron module jobs would lose access to MONARCH_* without env-first
    resolution.
    """

    _ALL_ENV_VARS = (
        "MONARCH_SESSION_ID",
        "MONARCH_CSRFTOKEN",
    )

    def test_env_takes_precedence_over_store(self, tmp_path, monkeypatch):
        from istota.config import Config, UserConfig
        from istota.money._loader import load_user_secrets

        cfg = Config(
            db_path=tmp_path / "istota.db",
            users={"alice": UserConfig()},
        )
        monkeypatch.setenv("MONARCH_SESSION_ID", "env-sid")
        monkeypatch.setenv("MONARCH_CSRFTOKEN", "env-csrf")
        called = []
        monkeypatch.setattr(
            "istota.credentials.store.get_secret",
            lambda *a, **kw: called.append(a) or "from-store",
        )

        result = load_user_secrets("alice", cfg)
        assert result == {"monarch": {
            "session_id": "env-sid",
            "csrftoken": "env-csrf",
        }}
        assert called == []

    def test_store_fallback_when_env_unset(self, tmp_path, monkeypatch):
        """Daemon-context: env unset, store wins."""
        from istota.config import Config, UserConfig
        from istota.money._loader import load_user_secrets

        cfg = Config(
            db_path=tmp_path / "istota.db",
            users={"alice": UserConfig()},
        )
        for v in self._ALL_ENV_VARS:
            monkeypatch.delenv(v, raising=False)

        def fake_get(db, u, s, k):
            return {
                "session_id": "store-sid",
                "csrftoken": "store-csrf",
            }.get(k)

        monkeypatch.setattr("istota.credentials.store.get_secret", fake_get)
        result = load_user_secrets("alice", cfg)
        assert result == {"monarch": {
            "session_id": "store-sid",
            "csrftoken": "store-csrf",
        }}

    def test_partial_env_partial_store(self, tmp_path, monkeypatch):
        """Mixed: env supplies one cookie, store fills the other."""
        from istota.config import Config, UserConfig
        from istota.money._loader import load_user_secrets

        cfg = Config(
            db_path=tmp_path / "istota.db",
            users={"alice": UserConfig()},
        )
        monkeypatch.setenv("MONARCH_SESSION_ID", "env-sid")
        monkeypatch.delenv("MONARCH_CSRFTOKEN", raising=False)

        def fake_get(db, u, s, k):
            return {"csrftoken": "store-csrf"}.get(k)

        monkeypatch.setattr("istota.credentials.store.get_secret", fake_get)
        result = load_user_secrets("alice", cfg)
        assert result == {"monarch": {
            "session_id": "env-sid",
            "csrftoken": "store-csrf",
        }}


class TestTaxPatterns:
    """The assistant's route to the SE account patterns, through `config_store`.

    The refusals are the store's, so a bad pattern fails here the way it does on
    the web page and the operator CLI.
    """

    @pytest.fixture
    def ctx(self, tmp_path):
        from istota.money import config_store
        from istota.money.cli import UserContext

        db_path = tmp_path / "money" / "data" / "money.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        config_store.init_db(db_path)
        config_store.replace_tax_patterns(db_path, {
            "se_income": ["Income"], "se_expense": ["Expenses:Business"],
        })
        return UserContext(data_dir=tmp_path / "money", ledgers=[], db_path=db_path)

    @pytest.fixture
    def run(self, ctx, capsys):
        import json as _json

        from istota.skills.money import main

        def _run(*argv):
            code = 0
            with patch.dict(os.environ, {"MONEY_USER": "alice"}, clear=True), \
                 patch("istota.config.load_config", return_value=MagicMock()), \
                 patch("istota.money.resolve_for_user", return_value=ctx):
                try:
                    main(["tax", "pattern", *argv])
                except SystemExit as exc:
                    code = exc.code
            return _json.loads(capsys.readouterr().out), code

        return _run

    def test_list(self, run):
        body, code = run("list")
        assert code == 0
        assert body == {
            "status": "ok",
            "patterns": {"se_income": ["Income"], "se_expense": ["Expenses:Business"]},
        }

    def test_narrowing_a_pattern_is_add_then_remove(self, run, ctx):
        from istota.money import config_store

        body, code = run("add", "--kind", "se_income", "--pattern", "Income:Consulting")
        assert code == 0
        assert body["state"] == "created"
        body, code = run("remove", "--kind", "se_income", "--pattern", "Income")
        assert code == 0
        assert body["state"] == "removed"
        assert config_store.list_tax_patterns(ctx.db_path)["se_income"] == ["Income:Consulting"]

    def test_repeating_either_write_is_a_noop(self, run):
        body, _ = run("add", "--kind", "se_income", "--pattern", "Income")
        assert body["state"] == "noop"
        body, _ = run("remove", "--kind", "se_income", "--pattern", "Income:Nope")
        assert body["state"] == "noop"

    def test_removing_the_last_pattern_is_refused(self, run, ctx):
        from istota.money import config_store

        body, code = run("remove", "--kind", "se_income", "--pattern", "Income")
        assert code == 1
        assert "last se_income pattern" in body["error"]
        assert config_store.list_tax_patterns(ctx.db_path)["se_income"] == ["Income"]

    @pytest.mark.parametrize("pattern", ["Income:[", ".*"])
    def test_a_bad_pattern_is_refused(self, run, ctx, pattern):
        from istota.money import config_store

        body, code = run("add", "--kind", "se_income", "--pattern", pattern)
        assert code == 1
        assert body["status"] == "error"
        assert config_store.list_tax_patterns(ctx.db_path)["se_income"] == ["Income"]

    def test_no_flag_names_another_user(self):
        err = _argparse_refusal(["tax", "pattern", "list", "--user", "bob"])
        assert "unrecognized arguments: --user" in err


class TestMonarchCategoryMap:
    """The host-side route for reading and setting a Monarch category mapping.

    Config rather than ledger work, so it goes to config_store directly rather
    than through the Click tree. The scope is always the task's own user:
    MONEY_USER is set by the framework from the task's user_id, and there is no
    flag that can name a different one.
    """

    @pytest.fixture
    def ctx(self, tmp_path):
        from istota.money import config_store
        from istota.money.cli import UserContext

        db_path = tmp_path / "money" / "data" / "money.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        config_store.init_db(db_path)
        return UserContext(
            data_dir=tmp_path / "money", ledgers=[], db_path=db_path,
        )

    @pytest.fixture
    def run(self, ctx, capsys):
        import json as _json

        from istota.skills.money import main

        def _run(argv):
            with patch.dict(os.environ, {"MONEY_USER": "alice"}, clear=True), \
                 patch("istota.config.load_config", return_value=MagicMock()), \
                 patch("istota.money.resolve_for_user", return_value=ctx):
                try:
                    main(argv)
                except SystemExit as exc:
                    # `_output` exits 1 after printing the error envelope.
                    # Anything else is argparse refusing the argv, which the
                    # scope and user-flag cases assert on directly.
                    if exc.code != 1:
                        raise
                    return _json.loads(capsys.readouterr().out), 1
            return _json.loads(capsys.readouterr().out), 0

        return _run

    def test_set_then_list(self, run):
        body, code = run([
            "monarch-category-map", "set", "--global",
            "--category", "Internet Services (Reimbursed)",
            "--account", "Expenses:Internet-Services",
        ])
        assert code == 0
        assert body["status"] == "ok"
        assert body["state"] == "created"

        body, code = run(["monarch-category-map", "list", "--global"])
        assert code == 0
        assert body["mapping"] == {
            "Internet Services (Reimbursed)": "Expenses:Internet-Services",
        }

    def test_set_refuses_an_account_beancount_cannot_parse(self, run):
        body, code = run([
            "monarch-category-map", "set", "--global",
            "--category", "Internet Services (Reimbursed)",
            "--account", "Expenses:Uncategorized:InternetServices(Reimbursed)",
        ])
        assert code == 1
        assert body["status"] == "error"
        assert "category-map" in body["error"]

        body, _ = run(["monarch-category-map", "list", "--global"])
        assert body["mapping"] == {}

    def test_set_on_a_profile_that_does_not_exist_is_an_error(self, run):
        body, code = run([
            "monarch-category-map", "set", "--profile", "nope",
            "--category", "Fees", "--account", "Expenses:Fees",
        ])
        assert code == 1
        assert body["status"] == "error"

    def test_a_scope_is_required(self, run):
        with pytest.raises(SystemExit) as exc:
            run(["monarch-category-map", "list"])
        assert exc.value.code == 2

    def test_there_is_no_flag_for_another_user(self, run):
        with pytest.raises(SystemExit) as exc:
            run([
                "monarch-category-map", "list", "--global", "--user", "bob",
            ])
        assert exc.value.code == 2

    def test_the_scope_comes_from_the_environment(self, ctx, capsys):
        from istota.skills.money import main

        with patch.dict(os.environ, {}, clear=True), \
             patch("istota.config.load_config", return_value=MagicMock()), \
             patch("istota.money.resolve_for_user", return_value=ctx), \
             pytest.raises(SystemExit):
            main(["monarch-category-map", "list", "--global"])
        assert "MONEY_USER not set" in capsys.readouterr().out


class TestTransactionRules:
    """The model-facing front end over the v2 rules.

    `list` and `test` read, `set` and `delete` write. `set` takes the same
    `--when` / `--then` grammar as `istota money rules`, from the same parser,
    so a refusal names the clause by position on both surfaces.

    The scope is always the task's own user. `MONEY_USER` is set by the
    framework from the task's user_id and no verb takes a user as an argument.
    """

    @pytest.fixture
    def ctx(self, tmp_path):
        from istota.money import config_store
        from istota.money.cli import UserContext

        db_path = tmp_path / "money" / "data" / "money.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        config_store.init_db(db_path)
        return UserContext(
            data_dir=tmp_path / "money", ledgers=[], db_path=db_path,
        )

    @pytest.fixture
    def run(self, ctx, capsys):
        import json as _json

        from istota.skills.money import main

        def _run(argv):
            with patch.dict(os.environ, {"MONEY_USER": "alice"}, clear=True), \
                 patch("istota.config.load_config", return_value=MagicMock()), \
                 patch("istota.money.resolve_for_user", return_value=ctx):
                try:
                    main(argv)
                except SystemExit as exc:
                    if exc.code != 1:
                        raise
                    return _json.loads(capsys.readouterr().out), 1
            return _json.loads(capsys.readouterr().out), 0

        return _run

    def _user_rules(self, run):
        body, _ = run(["transaction-rules", "list", "--origin", "user"])
        return body["rules"]

    SET = [
        "transaction-rules", "set", "--source", "monarch-api",
        "--when", "description:contains:GITHUB",
        "--then", "rename:GitHub",
        "--then", "category:Food › Groceries",
        "--then", "tags:business",
    ]

    def test_set_then_list(self, run, ctx):
        from istota.money import config_store

        body, code = run(self.SET)
        assert code == 0, body
        assert body["state"] == "created"
        rule = body["rule"]
        groceries = next(
            c["id"] for c in config_store.list_categories(ctx.db_path)
            if c["label"] == "Food › Groceries"
        )
        assert rule["conditions"] == [
            {"field": "description", "op": "contains", "value": "GITHUB"},
        ]
        assert rule["actions"] == [
            {"type": "rename", "payee": "GitHub"},
            {"type": "category", "category_id": groceries},
            {"type": "tags", "add": ["business"]},
        ]
        assert [r["id"] for r in self._user_rules(run)] == [rule["id"]]

    def test_a_rule_the_model_writes_is_a_user_rule(self, run):
        body, _ = run(self.SET)
        assert body["rule"]["origin"] == "user"

    def test_the_source_must_be_sent_rather_than_defaulted_into(self, run):
        """`''` is "any source". Not argparse's refusal, since `--id` makes the
        source conditional, so it is the verb's own check in the envelope."""
        body, code = run([a for a in self.SET if a not in ("--source", "monarch-api")])
        assert code == 1
        assert "--source" in body["error"]
        assert self._user_rules(run) == []

    def test_a_malformed_clause_is_named_by_position(self, run):
        body, code = run([
            "transaction-rules", "set", "--source", "",
            "--when", "description:contains:GITHUB",
            "--then", "rename:GitHub", "--then", "book:somewhere",
        ])
        assert code == 1
        assert body["error"].startswith("--then 2:")
        assert "somewhere" not in body["error"]

    def test_an_ambiguous_category_names_the_candidates(self, run):
        body, code = run([
            "transaction-rules", "set", "--source", "",
            "--when", "description:contains:POLICY", "--then", "category:Insurance",
        ])
        assert code == 1
        assert "--then 1:" in body["error"]
        assert "Group › Name" in body["error"]

    def test_set_with_an_id_replaces_only_what_it_names(self, run):
        created, _ = run(self.SET)
        rule = created["rule"]
        body, code = run([
            "transaction-rules", "set", "--id", str(rule["id"]),
            "--priority", "50", "--then", "notes:Hosting",
        ])
        assert code == 0, body
        assert body["state"] == "updated"
        assert body["rule"]["priority"] == 50
        assert body["rule"]["actions"] == [{"type": "notes", "notes": "Hosting"}]
        assert body["rule"]["conditions"] == rule["conditions"]
        assert body["rule"]["source"] == "monarch-api"

    def test_set_keeps_a_falsy_value_the_argv_named(self, run):
        created, _ = run(self.SET)
        body, code = run([
            "transaction-rules", "set", "--id", str(created["rule"]["id"]),
            "--source", "", "--priority", "0",
        ])
        assert code == 0
        assert (body["rule"]["source"], body["rule"]["priority"]) == ("", 0)

    def test_set_can_switch_a_rule_off_and_back_on(self, run):
        created, _ = run(self.SET)
        rule_id = created["rule"]["id"]
        run(["transaction-rules", "set", "--source", "monarch-api",
             "--when", "payee:iexact:Hosting Co", "--then", "notes:Hosting"])

        body, code = run(["transaction-rules", "set", "--id", str(rule_id), "--disable"])
        assert code == 0
        assert body["rule"]["enabled"] is False

        body, _ = run(["transaction-rules", "list", "--origin", "user", "--enabled-only"])
        assert [r["conditions"][0]["value"] for r in body["rules"]] == ["Hosting Co"]

        body, _ = run(["transaction-rules", "set", "--id", str(rule_id), "--enable"])
        assert body["rule"]["enabled"] is True

    def test_set_with_an_id_that_is_not_there(self, run):
        body, code = run([
            "transaction-rules", "set", "--id", "4242", "--then", "notes:X",
        ])
        assert code == 1
        assert "4242" in body["error"]

    def test_a_duplicate_names_the_id_to_update_and_not_the_value(self, run):
        """The loop the model has to be able to walk: a second `set` with the
        same conditions is refused with the id to pass to `--id`."""
        first, _ = run(self.SET)
        body, code = run([
            "transaction-rules", "set", "--source", "monarch-api",
            "--when", "description:contains:GITHUB", "--then", "notes:Other",
        ])
        assert code == 1
        assert f"id {first['rule']['id']}" in body["error"]
        assert "GITHUB" not in body["error"]

    def test_a_bad_account_is_refused_without_echoing_it(self, run):
        body, code = run([
            "transaction-rules", "set", "--source", "",
            "--when", "description:contains:GITHUB",
            "--then", "book:posting:expenses:nope",
        ])
        assert code == 1
        assert "--then 1:" in body["error"]
        assert "expenses:nope" not in body["error"]

    def test_delete_then_delete_again(self, run):
        created, _ = run(self.SET)
        rule_id = created["rule"]["id"]
        body, code = run(["transaction-rules", "delete", "--id", str(rule_id)])
        assert code == 0
        assert body == {"status": "ok", "state": "removed", "id": rule_id}
        body, code = run(["transaction-rules", "delete", "--id", str(rule_id)])
        assert code == 0
        assert body["state"] == "noop"
        assert self._user_rules(run) == []

    def test_writes_refuse_before_the_migration_has_run(self, run, monkeypatch):
        from istota.money import config_store

        monkeypatch.setattr(config_store, "_rules_v2_migrated", lambda conn: False)
        body, code = run(self.SET)
        assert code == 1
        assert "not migrated" in body["error"]

    def test_test_classifies_and_books(self, run):
        created, _ = run(self.SET)
        body, code = run([
            "transaction-rules", "test", "--ledger", "personal",
            "--source", "monarch-api", "--description", "GITHUB INC",
            "--amount", "12.00",
        ])
        assert code == 0, body
        assert body["classification"]["payee"] == "GitHub"
        assert body["classification"]["tags"] == ["business"]
        assert body["booking"]["posting"] == "Expenses:Food:Groceries"
        assert created["rule"]["id"] in [
            h["rule_id"] for h in body["classification"]["hits"]
        ]
        assert body["trace"]

    def test_test_reports_a_skip(self, run):
        run([
            "transaction-rules", "set", "--source", "",
            "--when", "tag:iexact:Personal", "--then", "skip", "--priority", "50",
        ])
        body, code = run([
            "transaction-rules", "test", "--ledger", "personal",
            "--source", "monarch-api", "--tag", "Personal",
        ])
        assert code == 0
        assert body["classification"]["skip"] is True
        assert body["booking"] is None

    def test_test_refuses_on_a_deployment_the_migration_has_not_reached(
        self, run, monkeypatch,
    ):
        from istota.money import config_store

        monkeypatch.setattr(config_store, "_rules_v2_migrated", lambda conn: False)
        body, code = run([
            "transaction-rules", "test", "--ledger", "personal",
            "--source", "monarch-api", "--category", "Software",
        ])
        assert code == 1
        assert "not migrated" in body["error"]

    def test_test_refuses_more_tags_than_the_http_test_does(self, run):
        from istota.money.core import rules as rule_engine

        args = []
        for i in range(rule_engine.MAX_PREVIEW_TAGS + 1):
            args += ["--tag", f"t{i}"]
        body, code = run([
            "transaction-rules", "test", "--ledger", "personal",
            "--source", "monarch-api", *args,
        ])
        assert code == 1
        assert str(rule_engine.MAX_PREVIEW_TAGS) in body["error"]

    def test_the_verbs(self):
        from istota.skills.money import build_parser

        rules = build_parser()._subparsers._group_actions[0].choices[
            "transaction-rules"
        ]
        assert set(rules._subparsers._group_actions[0].choices) == {
            "list", "set", "test", "delete",
        }

    def test_there_is_no_flag_for_another_user(self, run):
        assert "--user" in _argparse_refusal([
            "transaction-rules", "list", "--source", "monarch-api", "--user", "bob",
        ])

    def test_the_scope_comes_from_the_environment(self, ctx, capsys):
        from istota.skills.money import main

        with patch.dict(os.environ, {}, clear=True), \
             patch("istota.config.load_config", return_value=MagicMock()), \
             patch("istota.money.resolve_for_user", return_value=ctx), \
             pytest.raises(SystemExit):
            main(["transaction-rules", "list", "--source", "monarch-api"])
        assert "MONEY_USER not set" in capsys.readouterr().out


class TestCategories:
    """`categories list`: read only, the labels `transaction-rules set` takes."""

    @pytest.fixture
    def run(self, tmp_path, capsys):
        import json as _json

        from istota.money import config_store
        from istota.money.cli import UserContext
        from istota.skills.money import main

        db_path = tmp_path / "money" / "data" / "money.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        config_store.init_db(db_path)
        ctx = UserContext(data_dir=tmp_path / "money", ledgers=[], db_path=db_path)

        def _run(argv):
            with patch.dict(os.environ, {"MONEY_USER": "alice"}, clear=True), \
                 patch("istota.config.load_config", return_value=MagicMock()), \
                 patch("istota.money.resolve_for_user", return_value=ctx):
                main(argv)
            return _json.loads(capsys.readouterr().out), ctx

        return _run

    def test_list_carries_labels_and_hides_archived_on_request(self, run):
        from istota.money import config_store

        body, ctx = run(["categories", "list"])
        assert body["status"] == "ok"
        labels = {c["label"]: c for c in body["categories"]}
        assert labels["Food › Groceries"]["account"] == "Expenses:Food:Groceries"

        config_store.archive_category(ctx.db_path, labels["Food › Groceries"]["id"])
        body, _ = run(["categories", "list", "--active-only"])
        assert "Food › Groceries" not in {c["label"] for c in body["categories"]}

    def test_the_only_verb_is_list(self):
        from istota.skills.money import build_parser

        group = build_parser()._subparsers._group_actions[0].choices["categories"]
        assert set(group._subparsers._group_actions[0].choices) == {"list"}


class TestImportAndReview:
    """`import-file`, `review list` and `classify`, through `intake_ops`.

    The export is synthetic (`tests/money/fullview_export.py`); the money
    database and the ledger are real files, and the export sits in the
    user's workspace, the only place `import-file` may read it from.
    """

    EVERYDAY = "Everyday Card (Example Bank)"

    @pytest.fixture
    def ctx(self, tmp_path):
        from istota.money import config_store
        from istota.money.cli import UserContext
        from istota.money.db import init_db

        data_dir = tmp_path / "money"
        db_path = data_dir / "data" / "money.db"
        db_path.parent.mkdir(parents=True)
        config_store.init_db(db_path)
        init_db(db_path)
        ledger = data_dir / "ledgers" / "household.beancount"
        ledger.parent.mkdir()
        ledger.write_text('option "title" "household"\noption "operating_currency" "USD"\n')
        return UserContext(
            data_dir=data_dir, ledgers=[{"name": "household", "path": ledger}], db_path=db_path,
        )

    @pytest.fixture
    def export(self, tmp_path):
        from tests.money.fullview_export import Row, write_fullview_csv

        workspace = tmp_path / "mount" / "Users" / "alice"
        workspace.mkdir(parents=True)
        return write_fullview_csv(workspace / "Transactions.csv", [
            Row("Unlisted Vendor", "Dec-04-2026", "Uncharted", "Nothing Known", "EXPENSE",
                self.EVERYDAY, "-7.00"),
        ])

    @pytest.fixture
    def run(self, ctx, tmp_path, capsys):
        import json as _json
        from types import SimpleNamespace

        from istota.config import MoneyModuleConfig
        from tests.support.skill_cli import run_skill_main

        from istota.skills.money import main

        framework = SimpleNamespace(money=MoneyModuleConfig(classifier=False), db_path=None)
        env = {
            "MONEY_USER": "alice", "ISTOTA_USER_ID": "alice",
            "NEXTCLOUD_MOUNT_PATH": str(tmp_path / "mount"),
        }

        def _run(*argv):
            with patch.dict(os.environ, env, clear=True), \
                 patch("istota.config.load_config", return_value=framework), \
                 patch("istota.money.resolve_for_user", return_value=ctx):
                result = run_skill_main(main, list(argv))
            return result.envelope or _json.loads(result.stdout), result.exit_code

        return _run

    def _stored(self, ctx):
        from istota.money.db import get_db

        with get_db(ctx.db_path) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM money_transactions")]

    def test_without_yes_it_previews_and_imports_nothing(self, ctx, export, run):
        body, code = run("import-file", str(export))
        assert code == 0
        assert body["status"] == "ok"
        assert body["committed"] is False
        assert body["preview"]["unmapped_accounts"][0]["source_account"] == self.EVERYDAY
        assert body["preview"]["counts"]["unmapped"] == 1
        assert "--yes" in body["next"]
        assert self._stored(ctx) == []

    def test_the_preview_shows_the_rows_it_would_store(self, ctx, export, run):
        from istota.money import config_store

        config_store.create_import_account(
            ctx.db_path, source="fidelity-fullview-csv", source_account=self.EVERYDAY,
            ledgers={"household": "Liabilities:Example:Everyday"},
        )
        body, code = run("import-file", str(export))
        assert code == 0
        assert [r["description"] for r in body["preview"]["rows"]] == ["Unlisted Vendor"]
        assert body["preview"]["rows_omitted"] == 0
        assert self._stored(ctx) == []

    def test_yes_with_map_imports(self, ctx, export, run):
        body, code = run(
            "import-file", str(export), "--yes",
            "--map", f"{self.EVERYDAY}=Liabilities:Example:Everyday",
        )
        assert code == 0, body
        assert body["committed"] is True
        assert body["result"]["inserted"] == 1
        assert "Liabilities:Example:Everyday" in ctx.ledgers[0]["path"].read_text()

    def test_yes_with_an_account_unmapped_is_an_error(self, ctx, export, run):
        body, code = run("import-file", str(export), "--yes")
        assert code == 1
        assert body["unmapped_accounts"] == [self.EVERYDAY]
        assert self._stored(ctx) == []

    def _batches(self, ctx):
        from istota.money.db import get_db

        with get_db(ctx.db_path) as conn:
            return conn.execute("SELECT COUNT(*) FROM money_import_batches").fetchone()[0]

    def test_a_preview_while_another_import_runs_discards_its_batch(self, ctx, export, run):
        from istota.money import intake_ops

        with intake_ops.import_lock(ctx.db_path):
            body, code = run("import-file", str(export))
        assert code == 0, body
        assert (body["status"], body["committed"]) == ("ok", False)
        assert self._batches(ctx) == 0

    def test_an_import_while_another_runs_is_a_clean_error(self, ctx, export, run):
        from istota.money import intake_ops

        with intake_ops.import_lock(ctx.db_path):
            body, code = run(
                "import-file", str(export), "--yes",
                "--map", f"{self.EVERYDAY}=Liabilities:Example:Everyday",
            )
        assert code == 1
        assert body == {"status": "error", "error": "another import is running for this user"}
        assert self._stored(ctx) == []
        assert self._batches(ctx) == 0

    def test_a_file_outside_the_workspace_is_refused(self, ctx, tmp_path, run):
        from tests.money.fullview_export import Row, write_fullview_csv

        outside = write_fullview_csv(tmp_path / "elsewhere.csv", [Row()])
        body, code = run("import-file", str(outside), "--yes")
        assert code != 0
        assert self._stored(ctx) == []

    def test_review_list_and_classify(self, ctx, export, run):
        run("import-file", str(export), "--yes",
            "--map", f"{self.EVERYDAY}=Liabilities:Example:Everyday")
        body, code = run("review", "list", "--flag", "uncategorized")
        assert code == 0
        (row,) = body["transactions"]
        assert row["review_flags"] == ["uncategorized"]

        body, code = run(
            "classify", str(row["id"]), "--category", "Food › Groceries",
            "--payee", "Unlisted", "--tags", "",
        )
        assert code == 0, body
        assert body["transaction"]["category_label"] == "Food › Groceries"
        assert body["transaction"]["class_method"] == "user"
        assert "Expenses:Food:Groceries" in ctx.ledgers[0]["path"].read_text()

    def test_classify_refuses_an_unknown_category(self, ctx, export, run):
        run("import-file", str(export), "--yes",
            "--map", f"{self.EVERYDAY}=Liabilities:Example:Everyday")
        row_id = self._stored(ctx)[0]["id"]
        body, code = run("classify", str(row_id), "--category", "No Such Thing")
        assert code == 1
        assert "category" in body["error"]

    def test_classify_with_nothing_to_change_is_an_error(self, ctx, run):
        body, code = run("classify", "1")
        assert code == 1
        assert "at least one" in body["error"]


class TestDispatch:
    """One flat table, and the two fallbacks argparse used to reach.

    `main` was a nested if/elif over five sub-tables — the one skill CLI that
    could not hand its dispatch to `skills/_cli.run_skill_cli`, and so the one
    with no shared epilogue (ISSUE-465). Flattening forty verbs by hand is the
    kind of change that silently drops one, which is what the first test here
    is for: it reads the parser rather than a list written beside the table.
    """

    def _command_paths(self, parser) -> set[str]:
        """Every terminal command the parser declares, as the argv reads it."""
        import argparse as _argparse

        paths = set()
        for action in parser._actions:
            if not isinstance(action, _argparse._SubParsersAction):
                continue
            for name, sub in action.choices.items():
                nested = self._command_paths(sub)
                paths |= {f"{name} {leaf}" for leaf in nested} or {name}
        return paths

    def test_the_table_covers_every_command_the_parser_declares(self):
        from istota.skills.money import build_parser, commands

        assert self._command_paths(build_parser()) == set(commands())

    def test_the_table_resolves_its_handlers_when_it_is_built(self):
        """Not a style point about the constant this used to be: every skill
        CLI's table is read at dispatch, which is what lets a test swap a
        handler for a recorder. Frozen at import, four host-path refusal
        tests silently ran the real command instead.
        """
        from unittest.mock import patch as _patch

        from istota.skills.money import commands

        with _patch("istota.skills.money.cmd_list", "sentinel"):
            assert commands()["list"] == "sentinel"

    def test_every_group_names_the_dest_its_subparser_stores(self):
        from istota.skills.money import GROUP_ACTION_DEST, build_parser

        groups = {
            " ".join(path.split()[:depth])
            for path in self._command_paths(build_parser())
            for depth in range(1, len(path.split()))
        }
        assert groups == set(GROUP_ACTION_DEST)

    def test_a_group_with_no_action_prints_that_groups_help(self):
        from tests.support.skill_cli import run_skill_main

        from istota.skills.money import main

        run = run_skill_main(main, ["invoice"])
        assert run.exit_code == 0
        assert "generate" in run.stdout
        assert "sync-monarch" not in run.stdout

    def test_review_group_without_action_prints_review_help(self):
        from tests.support.skill_cli import run_skill_main
        from istota.skills.money import main

        result = run_skill_main(main, ["invoice", "review"])
        assert result.exit_code == 0
        assert "settle" in result.stdout
        assert "generate" not in result.stdout

    def test_no_command_at_all_prints_the_top_level_help(self):
        from tests.support.skill_cli import run_skill_main

        from istota.skills.money import main

        run = run_skill_main(main, [])
        assert run.exit_code == 1
        assert "sync-monarch" in run.stdout

    def test_a_raised_exception_comes_back_as_one_envelope(self):
        """What the facade adds that this skill did not have: a handler that
        raises used to reach the terminal as a traceback on stderr with nothing
        on stdout, which the scheduler reads as a step that produced no output.
        """
        from tests.support.skill_cli import run_skill_main

        from istota.skills.money import main

        with patch("istota.skills.money._run", side_effect=RuntimeError("boom")):
            run = run_skill_main(main, ["list"])

        assert run.exit_code == 1
        assert run.envelope == {"status": "error", "error": "boom"}


class TestWorkExport:
    """`work export` reads the store directly and writes through `write_resolved`."""

    def _ctx(self, tmp_path, monkeypatch):
        from istota.money.cli import UserContext
        from istota.money.work import add_work_entry
        import istota.skills.money as skill

        data_dir = tmp_path / "money"
        ctx = UserContext(data_dir=data_dir, db_path=data_dir / "data" / "money.db")
        add_work_entry(data_dir, "2026-03-01", "acme", "dev", qty=2, description="Work")
        monkeypatch.setattr(skill, "_resolve_context", lambda: ("alice", None, ctx, None))
        return skill

    def test_out_writes_the_file(self, tmp_path, monkeypatch, capsys):
        import argparse
        import json

        skill = self._ctx(tmp_path, monkeypatch)
        out = tmp_path / "exports" / "work.json"
        skill.cmd_work_export(argparse.Namespace(format="json", year=None, out=str(out)))
        report = json.loads(capsys.readouterr().out)
        assert report["status"] == "ok"
        assert report["path"] == str(out)
        assert report["entries"] == 1
        assert json.loads(out.read_text())["entries"][0]["description"] == "Work"

    def test_no_out_prints_the_csv(self, tmp_path, monkeypatch, capsys):
        import argparse

        skill = self._ctx(tmp_path, monkeypatch)
        skill.cmd_work_export(argparse.Namespace(format="csv", year=2026, out=None))
        lines = capsys.readouterr().out.splitlines()
        assert lines[0].startswith("uid,date,client")
        assert "Work" in lines[1]

    def test_parser_takes_the_flags(self):
        from istota.skills.money import build_parser

        args = build_parser().parse_args(
            ["work", "export", "--format", "json", "--year", "2025"])
        assert (args.format, args.year, args.out) == ("json", 2025, None)
        assert "invalid choice" in _argparse_refusal(["work", "export", "--format", "xlsx"])
