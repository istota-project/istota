"""`istota-skill skills show <name>` against the real bundled skills, in process.

The path a menu skill's body reaches the model by, with the config, the user
and the environment the CLI reads stubbed to one user, `alice`.
"""

import argparse
from pathlib import Path

from istota.config import Config, UserConfig

BUNDLED_SKILLS = Path(__file__).resolve().parents[2] / "src" / "istota" / "skills"


def show_bundled_skill(name: str, config: Config, *, tmp_path, monkeypatch, capsys,
                       user: UserConfig | None = None) -> str:
    """What `skills show <name>` prints: the body, or the error envelope."""
    from istota.skills.skills import cmd_show

    config.bundled_skills_dir = BUNDLED_SKILLS
    config.skills_dir = tmp_path / "operator_skills"
    config.users = {"alice": user or UserConfig()}
    monkeypatch.setattr("istota.config.load_config", lambda *a, **kw: config)
    monkeypatch.setenv("ISTOTA_USER_ID", "alice")
    monkeypatch.delenv("ISTOTA_EXPERIMENTAL_FEATURES", raising=False)
    try:
        cmd_show(argparse.Namespace(name=name))
    except SystemExit:
        pass
    return capsys.readouterr().out
