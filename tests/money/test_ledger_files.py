"""Creating a ledger file: `money.ledger_files.create_ledger`."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from istota.money import _migrate, config_store, ledger_files
from istota.money.cli import UserContext
from istota.money.core.ledger import run_bean_check


def _ctx(tmp_path: Path, *, user_root: bool = True) -> UserContext:
    root = tmp_path / "Users" / "alice"
    data_dir = root / "bot" / "money"
    (data_dir / "ledgers").mkdir(parents=True)
    db_path = data_dir / "data" / "money.db"
    config_store.init_db(db_path)
    ctx = UserContext(data_dir=data_dir, ledgers=[], db_path=db_path)
    if user_root:
        ctx.user_root = root
    return ctx


def _ledgers_dir(ctx: UserContext) -> Path:
    return Path(ctx.data_dir) / "ledgers"


class TestValidateLedgerName:
    @pytest.mark.parametrize("name, expected", [
        ("studio", "studio"),
        ("Studio", "studio"),
        ("a", "a"),
        ("side-project_2", "side-project_2"),
        ("x" * 40, "x" * 40),
    ])
    def test_a_good_name_is_lowercased(self, name, expected):
        assert ledger_files.validate_ledger_name(name, []) == expected

    @pytest.mark.parametrize("name", [
        "", "-studio", "_studio", "stu dio", "studio.beancount", "../studio",
        "studio/x", "x" * 41, "stüdio", None, 3,
    ])
    def test_a_bad_name_is_refused_on_the_name_field(self, name):
        with pytest.raises(ValueError) as exc:
            ledger_files.validate_ledger_name(name, [])
        assert exc.value.field == "name"

    def test_an_existing_name_is_refused_whatever_its_case(self):
        with pytest.raises(ValueError) as exc:
            ledger_files.validate_ledger_name("studio", ["Main", "Studio"])
        assert exc.value.field == "name"


class TestCreateLedger:
    def test_an_empty_ledger_holds_the_two_options_and_passes_the_check(self, tmp_path):
        ctx = _ctx(tmp_path)
        path = ledger_files.create_ledger(ctx, "Studio", title="Studio books", currency="EUR")
        assert path == _ledgers_dir(ctx) / "studio.beancount"
        assert path.read_text() == (
            'option "title" "Studio books"\n'
            'option "operating_currency" "EUR"\n'
        )
        assert run_bean_check(path) == (True, [])

    def test_defaults_are_the_name_and_usd(self, tmp_path):
        ctx = _ctx(tmp_path)
        path = ledger_files.create_ledger(ctx, "studio")
        assert 'option "title" "studio"' in path.read_text()
        assert 'option "operating_currency" "USD"' in path.read_text()

    def test_a_title_is_quoted_as_a_beancount_string(self, tmp_path):
        ctx = _ctx(tmp_path)
        path = ledger_files.create_ledger(ctx, "studio", title='Say "hi" \\ there')
        assert 'option "title" "Say \\"hi\\" \\\\ there"' in path.read_text()
        assert run_bean_check(path)[0] is True

    def test_the_starter_chart_follows_with_its_own_options_replaced(self, tmp_path):
        ctx = _ctx(tmp_path)
        path = ledger_files.create_ledger(
            ctx, "studio", title="Studio", currency="EUR", starter=True,
        )
        text = path.read_text()
        assert text.count('option "title"') == 1
        assert 'option "title" "Studio"' in text
        assert text.count('option "operating_currency"') == 1
        assert 'option "operating_currency" "EUR"' in text
        assert "Equity:Opening-Balances" in text
        # The starter's accounts follow its currency, so a ledger in another
        # currency is not born refusing its own entries.
        assert "Assets:Checking              EUR" in text
        assert not [
            line for line in text.splitlines() if " open " in line and line.endswith("USD")
        ]
        assert run_bean_check(path) == (True, [])

    def test_the_starter_keeps_its_own_options_when_none_are_given(self, tmp_path):
        ctx = _ctx(tmp_path)
        path = ledger_files.create_ledger(ctx, "studio", starter=True)
        bundled = _migrate._read_bundled_default_ledger()
        assert path.read_text() == bundled

    @pytest.mark.parametrize("fields, field", [
        ({"currency": "usd dollars"}, "currency"),
        ({"currency": "U"}, "currency"),
        ({"title": "two\nlines"}, "title"),
        ({"title": "x" * 101}, "title"),
        ({"title": 7}, "title"),
    ])
    def test_a_bad_title_or_currency_is_refused_and_nothing_is_written(
        self, tmp_path, fields, field,
    ):
        ctx = _ctx(tmp_path)
        with pytest.raises(ValueError) as exc:
            ledger_files.create_ledger(ctx, "studio", **fields)
        assert exc.value.field == field
        assert list(_ledgers_dir(ctx).iterdir()) == []

    def test_a_lowercase_currency_is_uppercased(self, tmp_path):
        ctx = _ctx(tmp_path)
        path = ledger_files.create_ledger(ctx, "studio", currency="eur")
        assert 'option "operating_currency" "EUR"' in path.read_text()

    def test_a_name_clashing_with_an_existing_ledger_is_refused(self, tmp_path):
        ctx = _ctx(tmp_path)
        (_ledgers_dir(ctx) / "Studio.beancount").write_text("; mine\n")
        with pytest.raises(ValueError) as exc:
            ledger_files.create_ledger(ctx, "studio")
        assert exc.value.field == "name"
        assert (_ledgers_dir(ctx) / "Studio.beancount").read_text() == "; mine\n"

    def test_a_clash_with_a_context_ledger_outside_the_folder_is_refused(self, tmp_path):
        ctx = _ctx(tmp_path)
        elsewhere = tmp_path / "elsewhere.beancount"
        elsewhere.write_text("; mine\n")
        ctx.ledgers = [{"name": "Studio", "path": elsewhere}]
        with pytest.raises(ValueError) as exc:
            ledger_files.create_ledger(ctx, "studio")
        assert exc.value.field == "name"

    def test_something_already_at_the_name_is_never_overwritten(self, tmp_path):
        ctx = _ctx(tmp_path)
        # A directory is not discovered as a ledger, so only the exclusive
        # create can stop this.
        (_ledgers_dir(ctx) / "studio.beancount").mkdir()
        with pytest.raises(ledger_files.LedgerExistsError):
            ledger_files.create_ledger(ctx, "studio")
        assert (_ledgers_dir(ctx) / "studio.beancount").is_dir()

    def test_a_link_at_the_name_is_refused_and_its_target_untouched(self, tmp_path):
        ctx = _ctx(tmp_path)
        target = tmp_path / "outside.txt"
        target.write_text("keep me\n")
        os.symlink(target, _ledgers_dir(ctx) / "studio.beancount")
        # Discovery follows the link and lists it as a ledger, so the name
        # check refuses first; the exclusive create would refuse it anyway.
        with pytest.raises(ValueError) as exc:
            ledger_files.create_ledger(ctx, "studio")
        assert exc.value.field == "name"
        assert target.read_text() == "keep me\n"
        assert (_ledgers_dir(ctx) / "studio.beancount").is_symlink()

    def test_a_dangling_link_at_the_name_creates_nothing_at_its_target(self, tmp_path):
        ctx = _ctx(tmp_path)
        target = tmp_path / "planted.beancount"
        os.symlink(target, _ledgers_dir(ctx) / "studio.beancount")
        with pytest.raises(ledger_files.LedgerExistsError):
            ledger_files.create_ledger(ctx, "studio")
        assert not target.exists()

    def test_a_ledgers_folder_linked_out_of_the_users_tree_is_refused(self, tmp_path):
        ctx = _ctx(tmp_path)
        outside = tmp_path / "outside"
        outside.mkdir()
        _ledgers_dir(ctx).rmdir()
        os.symlink(outside, _ledgers_dir(ctx))
        with pytest.raises(ledger_files.LedgerFolderError):
            ledger_files.create_ledger(ctx, "studio")
        assert list(outside.iterdir()) == []

    def test_without_a_user_root_the_folder_itself_must_not_be_a_link(self, tmp_path):
        ctx = _ctx(tmp_path, user_root=False)
        outside = tmp_path / "outside"
        outside.mkdir()
        _ledgers_dir(ctx).rmdir()
        os.symlink(outside, _ledgers_dir(ctx))
        with pytest.raises(ledger_files.LedgerFolderError):
            ledger_files.create_ledger(ctx, "studio")
        assert list(outside.iterdir()) == []

    def test_without_a_user_root_a_plain_folder_works(self, tmp_path):
        ctx = _ctx(tmp_path, user_root=False)
        assert ledger_files.create_ledger(ctx, "studio").is_file()

    def test_a_starter_that_fails_the_check_is_removed_and_its_errors_returned(
        self, tmp_path,
    ):
        ctx = _ctx(tmp_path)
        override = Path(ctx.data_dir) / "config" / "main.beancount"
        override.parent.mkdir(parents=True)
        override.write_text(
            'option "title" "Broken"\n'
            'option "operating_currency" "USD"\n'
            "2020-01-01 open Assets:Cash USD\n"
            '2020-02-01 * "Unbalanced"\n'
            "  Assets:Cash  5.00 USD\n"
            "  Expenses:Nowhere  -3.00 USD\n"
        )
        with pytest.raises(ledger_files.LedgerCheckError) as exc:
            ledger_files.create_ledger(ctx, "studio", starter=True)
        assert exc.value.errors
        assert exc.value.field == "starter"
        assert not (_ledgers_dir(ctx) / "studio.beancount").exists()

    def test_no_starter_available_is_refused_on_the_starter_field(
        self, tmp_path, monkeypatch,
    ):
        ctx = _ctx(tmp_path)
        monkeypatch.setattr(_migrate, "_read_bundled_default_ledger", lambda: None)
        with pytest.raises(ValueError) as exc:
            ledger_files.create_ledger(ctx, "studio", starter=True)
        assert exc.value.field == "starter"
        assert list(_ledgers_dir(ctx).iterdir()) == []


class TestSeedDefaultLedgerThroughCreate:
    @pytest.fixture(autouse=True)
    def _seed_on(self, monkeypatch):
        monkeypatch.delenv("ISTOTA_MONEY_SKIP_DEFAULT_SEED", raising=False)

    def test_seeds_once_through_create_ledger(self, tmp_path, monkeypatch):
        ctx = _ctx(tmp_path)
        calls = []
        real = ledger_files.create_ledger

        def spy(*args, **kwargs):
            calls.append((args[1:], kwargs))
            return real(*args, **kwargs)

        monkeypatch.setattr(ledger_files, "create_ledger", spy)
        assert _migrate.seed_default_ledger(ctx) is not None
        assert _migrate.seed_default_ledger(ctx) is None
        assert calls == [(("main",), {"starter": True})]
        main = _ledgers_dir(ctx) / "main.beancount"
        assert main.read_text() == _migrate._read_bundled_default_ledger()

    def test_a_link_planted_at_main_is_not_followed(self, tmp_path):
        ctx = _ctx(tmp_path)
        target = tmp_path / "planted.txt"
        os.symlink(target, _ledgers_dir(ctx) / "main.beancount")
        assert _migrate.seed_default_ledger(ctx) is None
        assert not target.exists()

    def test_a_broken_override_is_not_seeded_and_is_not_retried_until_edited(
        self, tmp_path, monkeypatch,
    ):
        ctx = _ctx(tmp_path)
        override = Path(ctx.data_dir) / "config" / "main.beancount"
        override.parent.mkdir(parents=True)
        override.write_text('2020-02-01 * "Unbalanced"\n  Assets:Cash  5.00 USD\n')
        assert _migrate.seed_default_ledger(ctx) is None
        assert not (_ledgers_dir(ctx) / "main.beancount").exists()
        assert config_store.get_meta(
            ctx.db_path, _migrate._DEFAULT_LEDGER_SENTINEL_KEY,
        ) is None

        calls = []
        monkeypatch.setattr(
            ledger_files, "create_ledger",
            lambda *a, **k: calls.append(1),
        )
        assert _migrate.seed_default_ledger(ctx) is None
        assert calls == []

        monkeypatch.undo()
        monkeypatch.delenv("ISTOTA_MONEY_SKIP_DEFAULT_SEED", raising=False)
        override.write_text(
            'option "title" "Fixed"\noption "operating_currency" "USD"\n'
            "2020-01-01 open Assets:Cash USD\n"
        )
        assert _migrate.seed_default_ledger(ctx) is not None
        assert "Fixed" in (_ledgers_dir(ctx) / "main.beancount").read_text()


class TestResolveForUserOrdersLedgers:
    """Through the real loader: discovery, `order_ledgers`, then the default."""

    def test_the_users_order_and_archive_decide_ledgers_zero(self, tmp_path):
        from istota.money._loader import resolve_for_user
        from tests.test_web_app import _make_config

        config = _make_config(tmp_path)
        ctx = resolve_for_user("alice", config)
        assert ctx.user_root is not None
        for name in ("alpha", "beta"):
            ledger_files.create_ledger(ctx, name)
        assert [e["name"] for e in resolve_for_user("alice", config).ledgers] == [
            "alpha", "beta",
        ]

        config_store.set_ledger_order(ctx.db_path, ["beta", "alpha"],
                                      known_ledgers=["alpha", "beta"])
        assert [e["name"] for e in resolve_for_user("alice", config).ledgers] == [
            "beta", "alpha",
        ]

        config_store.archive_ledger(ctx.db_path, "beta", known_ledgers=["alpha", "beta"])
        assert [e["name"] for e in resolve_for_user("alice", config).ledgers] == [
            "alpha", "beta",
        ]
