"""The `istota` logger must not survive a test.

`logging` is a process global, and one test could poison every later one in
the same xdist worker: `setup_logging` raises the `istota` logger to INFO and
binds a `StreamHandler` to `sys.stderr` as it is at that moment, then sets a
module flag that makes it permanent. Called under `capsys` — as
`tests/test_cli_session.py` does through `cli.main()` — the handler holds the
capture object pytest closes at teardown, so every later `istota.*` record at
INFO or above raises inside `emit` and `logging.Handler.handleError` prints a
traceback to whatever `sys.stderr` is *then*. Inside a `CliRunner` that is the
invocation's own buffer, and click's `Result.output` mixes stdout and stderr,
so the traceback reaches the value the test parses.

Both tests here drive the mechanism rather than asserting on a neighbour's
leftovers: a test that reads global state a *previous* test was supposed to
have cleaned passes vacuously whenever xdist puts the two on different workers.
"""

from __future__ import annotations

import logging

import pytest

from istota import logging_setup
from istota.config import Config

from . import conftest


def _poison() -> None:
    logging_setup.setup_logging(Config())


class TestResetLogging:
    def test_it_puts_back_the_level_as_well_as_the_handlers(self):
        istota = logging.getLogger("istota")
        _poison()
        assert istota.handlers, "setup_logging did not install a handler"
        assert istota.level == logging.INFO

        logging_setup.reset_logging()

        assert istota.handlers == []
        # The half that used to be left behind. It decides whether an INFO
        # record is created at all, so leaving it is enough on its own to
        # change what a later test sees.
        assert istota.level == logging.NOTSET
        assert logging_setup._initialized is False


class TestTheAutouseFixture:
    def test_teardown_restores_what_setup_snapshotted(self):
        """Drive the fixture's own generator, so the assertion is about this
        fixture and not about whichever test ran before this one."""
        gen = conftest._reset_istota_logging.__wrapped__()
        next(gen)  # setup: snapshot

        _poison()
        istota = logging.getLogger("istota")
        assert istota.handlers
        assert istota.level == logging.INFO
        assert logging_setup._initialized is True

        with pytest.raises(StopIteration):
            next(gen)  # teardown

        assert istota.handlers == []
        assert istota.level == logging.NOTSET
        assert logging_setup._initialized is False


class TestQuietConsole:
    @pytest.mark.parametrize("argv, shown", [
        (["list"], False),
        (["-v", "list"], True),
        (["briefings", "x"], False),
        (["money", "list"], False),
        (["run"], True),
        (["serve"], True),
    ])
    def test_a_one_off_command_shows_warnings_only_and_the_file_gets_all(
        self, argv, shown, tmp_path, monkeypatch, capsys,
    ):
        from istota import cli, cli_briefings, cli_money

        log = logging.getLogger("istota.quiet_console_test")

        def handler(*_args):
            log.info("an info line")
            log.warning("a warning line")

        config = Config()
        config.logging.output = "both"
        config.logging.file = str(tmp_path / "istota.log")
        monkeypatch.setattr(cli, "load_config", lambda *_: config)
        for name in ("cmd_list", "cmd_run", "cmd_serve"):
            monkeypatch.setattr(cli, name, handler)
        monkeypatch.setattr(cli_briefings, "dispatch", handler)
        monkeypatch.setattr(cli_money, "dispatch_operational", handler)
        monkeypatch.setattr("sys.argv", ["istota", *argv])
        logging_setup.reset_logging()

        try:
            cli.main()
        except SystemExit as e:
            assert not e.code

        stderr = capsys.readouterr().err
        assert ("an info line" in stderr) is shown
        assert "a warning line" in stderr
        assert "an info line" in (tmp_path / "istota.log").read_text()
