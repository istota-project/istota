"""`istota.cli.build_parser`: the parser the documentation guards read."""

from __future__ import annotations

import argparse

from istota.cli import build_parser


def test_build_parser_returns_the_istota_parser():
    parser = build_parser()

    [commands] = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    assert {"task", "user", "secret", "kv", "money", "migrate", "doctor"} <= set(commands.choices)

    args = parser.parse_args(["-c", "x.toml", "kv", "get", "prefs", "color", "-u", "alice"])
    assert (args.config, args.command, args.kv_action) == ("x.toml", "kv", "get")
    assert (args.namespace, args.key, args.user) == ("prefs", "color", "alice")
