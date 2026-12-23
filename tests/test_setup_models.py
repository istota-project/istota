"""The models step of setup: the suggested model, one model per tier, prices.

The same answers have to give the same config from the terminal's prompts, its
`--yes` flags, the web setup's draft, `istota apply` and the management role.
"""

import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from istota import setup_wizard
from istota.llm.catalog import ModelInfo, latest_shipped_id, shipped_anthropic_models
from istota.settings_plan.role_input import convert_role_input
from istota.setup_wizard import ContainerAnswers

ROOT = Path(__file__).resolve().parents[1]
TIERS = ("fast", "general", "smart")


@pytest.fixture(autouse=True)
def _no_credentials_in_env(monkeypatch):
    for name in (
        "ISTOTA_BRAIN_NATIVE_API_KEY", "ISTOTA_PROVIDER_ANTHROPIC_API_KEY",
        "ISTOTA_PROVIDER_OPENROUTER_API_KEY", "ISTOTA_SETUP_SHAPE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("istota.modules.module_available", lambda _name: True)


class _Catalog:
    """`fetch_openrouter_catalog`, answered from memory."""

    def __init__(self):
        self.calls = 0
        self.fail = False

    async def __call__(self, _base_url, **_kwargs):
        self.calls += 1
        if self.fail:
            raise OSError("no route")
        return {m.id: m for m in (
            _info("vendor/cheap", 0.019, 0.13),
            _info("vendor/dear", 2.0, 10.0),
            _info("vendor/free", 0.0, 0.0),
            _info("vendor/no-tools", 1.0, 1.0, supports_tools=False),
        )}


def _info(model_id, price_in, price_out, **changes):
    return ModelInfo(
        id=model_id, context_window=200_000, max_output_tokens=0,
        input_price_per_mtok=price_in, output_price_per_mtok=price_out, **changes,
    )


@pytest.fixture(autouse=True)
def catalog(monkeypatch):
    from istota.llm import discovery

    fake = _Catalog()
    monkeypatch.setattr(discovery, "fetch_openrouter_catalog", fake)
    return fake


def _args(tmp_path, **kw):
    base = dict(
        shape="container", vm_dir=str(tmp_path / "vm"), data_dir=str(tmp_path / "data"),
        yes=True, user="alice", brain="native", native_provider="openrouter",
    )
    return SimpleNamespace(**{**base, **kw})


def _collect(tmp_path, prompts=None, replies=None, prior=None, said=None, **kw):
    """The terminal's answers; `replies` maps a word of a prompt to what is typed."""

    def answer(prompt):
        if prompts is not None:
            prompts.append(prompt)
        for word, reply in (replies or {}).items():
            if word in prompt:
                return reply
        return ""

    return setup_wizard.collect_container_answers(
        _args(tmp_path, **kw), input_fn=answer,
        out=(said.append if said is not None else lambda *_: None),
        getpass_fn=lambda _prompt: "a-key", prior=prior,
    )


def _document(a):
    return setup_wizard.container_config_document(a, inline_credentials=False)


class TestTheSuggestedModel:
    def test_openrouters_is_the_one_in_the_data_file(self):
        import json
        from importlib.resources import files

        data = json.loads(files("istota.llm").joinpath("data/setup_defaults.json").read_text())
        assert data == {"openrouter": setup_wizard.default_openrouter_model()}

    def test_it_is_written_nowhere_else_in_the_package(self):
        model = setup_wizard.default_openrouter_model()
        found = [
            str(path.relative_to(ROOT))
            for root in ("src/istota", "web/src")
            for path in (ROOT / root).rglob("*")
            if path.suffix in {".py", ".ts", ".svelte", ".json", ".toml", ".md"} and model in path.read_text()
        ]
        assert found == ["src/istota/llm/data/setup_defaults.json"]

    def test_the_reference_page_names_it(self):
        page = (ROOT / "docs/reference/setup-questions.md").read_text()
        assert f"`{setup_wizard.default_openrouter_model()}`" in page

    def test_it_does_not_follow_the_anthropic_catalogue(self):
        assert latest_shipped_id("sonnet") not in setup_wizard.default_openrouter_model()

    @pytest.mark.parametrize("provider,expected", [
        ("anthropic", setup_wizard.default_anthropic_model),
        ("openrouter", setup_wizard.default_openrouter_model),
    ])
    @pytest.mark.parametrize("yes", [True, False])
    def test_the_terminal_takes_it(self, tmp_path, monkeypatch, provider, expected, yes):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "k")
        a = _collect(tmp_path, native_provider=provider, yes=yes)
        assert a.native_model == expected()

    @pytest.mark.parametrize("url,expected", [
        (setup_wizard.DEFAULT_ANTHROPIC_BASE_URL, setup_wizard.default_anthropic_model),
        (setup_wizard.DEFAULT_OPENROUTER_BASE_URL, setup_wizard.default_openrouter_model),
    ])
    def test_a_draft_that_names_none_takes_it(self, url, expected):
        a = setup_wizard.answers_from_payload({
            "user_id": "alice", "brain_kind": "native", "native_base_url": url, "native_api_key": "k",
        })
        assert a.native_model == expected()

    @pytest.mark.parametrize("yes", [True, False])
    def test_an_own_server_gets_none_on_the_terminal(self, tmp_path, monkeypatch, yes):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "k")
        prompts = []
        with pytest.raises(setup_wizard.SetupError, match="needs a model"):
            _collect(
                tmp_path, prompts, native_provider="local",
                native_base_url="http://192.0.2.10:8080/v1", yes=yes,
            )
        assert not [p for p in prompts if "claude" in p.lower() or setup_wizard.default_openrouter_model() in p]

    def test_an_own_server_gets_none_on_the_web(self):
        a = setup_wizard.answers_from_payload({
            "user_id": "alice", "brain_kind": "native",
            "native_base_url": "http://192.0.2.10:8080/v1", "native_api_key": "k",
        })
        assert a.native_model == ""
        assert [e.field for e in setup_wizard.validate_container_answers(a)] == ["native_model"]

    def test_a_blanked_model_is_refused_rather_than_replaced(self):
        a = setup_wizard.answers_from_payload({
            "user_id": "alice", "brain_kind": "native", "native_model": " ", "native_api_key": "k",
        })
        assert [e.field for e in setup_wizard.validate_container_answers(a)] == ["native_model"]


class TestTheTiers:
    def _answers(self, **kw):
        base = dict(
            user_id="alice", brain_kind="native", native_provider="openrouter",
            native_model="vendor/dear", native_api_key="k",
        )
        return ContainerAnswers(**{**base, **kw})

    def test_with_one_model_nothing_is_written(self):
        assert "models" not in _document(self._answers())

    def test_a_tier_equal_to_the_main_model_is_not_written(self):
        assert "models" not in _document(self._answers(native_model_smart="vendor/dear"))

    def test_a_chosen_tier_is_an_alias_target_for_the_provider(self):
        document = _document(self._answers(native_model_fast="vendor/cheap", native_model_smart="vendor/dear:high"))
        assert document["models"] == {"aliases": {
            "fast": {"openrouter": "vendor/cheap"},
            "smart": {"openrouter": "vendor/dear:high"},
        }}

    def test_an_own_providers_tier_is_under_its_id(self):
        document = _document(self._answers(
            native_provider="local", native_base_url="http://192.0.2.10:8080/v1", native_model_fast="small",
        ))
        assert document["models"] == {"aliases": {"fast": {"local": "small"}}}

    def test_a_subscription_writes_none(self):
        a = self._answers(brain_kind="claude_code", claude_code_oauth_token="t", native_model_fast="vendor/cheap")
        assert "models" not in _document(a)

    def test_the_brain_runs_each_tier_on_its_model(self, tmp_path):
        from istota.brain import make_brain
        from istota.config import load_config
        from istota.lib import toml_write

        path = tmp_path / "config.toml"
        path.write_text(toml_write.dumps(_document(self._answers(native_model_fast="vendor/cheap"))))
        brain = make_brain(load_config(path).brain)
        assert brain.resolve_model_name("fast") == "vendor/cheap"
        assert brain.resolve_model_name("classifier") == "vendor/cheap"
        assert brain.resolve_model_name("smart") == "vendor/dear"

    @pytest.mark.parametrize("aliases,expected", [
        ('fast = { openrouter = "vendor/cheap" }', "vendor/cheap"),
        ('fast = { openrouter = { model = "vendor/cheap", effort = "low" } }', "vendor/cheap:low"),
        ('fast = "vendor/cheap"', "vendor/cheap"),
        ('fast = { openrouter = { effort = "low" } }', ""),
        ('fast = { anthropic = "haiku" }', ""),
        ("fast = 3", ""),
    ])
    def test_a_rerun_reads_a_hand_written_tier(self, tmp_path, aliases, expected):
        config = tmp_path / "data" / "config"
        config.mkdir(parents=True)
        (config / "config.toml").write_text(
            '[brain]\nkind = "native"\n[brain.native]\nprovider = "openrouter"\nmodel = "vendor/dear"\n'
            f"[models.aliases]\n{aliases}\n"
        )
        prior = setup_wizard.prior_answers(tmp_path / "data", None)
        assert prior.native_model_fast == expected
        assert prior.native_model_general == ""

    def test_another_provider_drops_the_old_ones_models(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "k")
        prior = self._answers(native_model_fast="vendor/cheap")
        a = _collect(tmp_path, prior=prior, native_provider="anthropic")
        assert a.native_model == setup_wizard.default_anthropic_model()
        assert "models" not in _document(a)

    def test_the_same_provider_keeps_them(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "k")
        prior = self._answers(native_model_fast="vendor/cheap")
        a = _collect(tmp_path, prior=prior, native_provider=None, brain=None)
        assert (a.native_model, a.native_model_fast) == ("vendor/dear", "vendor/cheap")

    def test_another_provider_on_the_web_drops_them_too(self):
        a = setup_wizard.answers_from_payload(
            {"native_base_url": setup_wizard.DEFAULT_ANTHROPIC_BASE_URL},
            base=self._answers(native_model_fast="vendor/cheap"),
        )
        assert a.native_model == setup_wizard.default_anthropic_model()
        assert a.native_model_fast == ""


class TestTheTerminalsQuestions:
    def test_enter_keeps_one_model_and_asks_for_no_tier(self, tmp_path):
        prompts = []
        a = _collect(tmp_path, prompts, yes=False)
        assert "models" not in _document(a)
        assert not [p for p in prompts if "Model for" in p]

    def test_a_tier_can_be_given_its_own_model(self, tmp_path):
        a = _collect(tmp_path, yes=False, replies={
            "Main model": "vendor/dear", "one model for": "n", "Model for fast": "vendor/cheap",
        })
        assert _document(a)["models"] == {"aliases": {"fast": {"openrouter": "vendor/cheap"}}}

    def test_going_back_to_one_model_removes_the_tiers(self, tmp_path):
        prior = ContainerAnswers(
            user_id="alice", brain_kind="native", native_provider="openrouter",
            native_model="vendor/dear", native_api_key="k", native_model_fast="vendor/cheap",
        )
        a = _collect(tmp_path, prior=prior, yes=False, native_provider=None, replies={"one model for": "y"})
        assert "models" not in _document(a)

    def test_it_says_the_listed_price(self, tmp_path, catalog):
        said = []
        _collect(tmp_path, said=said, yes=False, replies={"Main model": "vendor/cheap"})
        assert [line for line in said if "$0.019" in line and "$0.13" in line]
        assert catalog.calls == 1

    def test_a_tiers_price_ignores_its_effort(self, tmp_path):
        said = []
        _collect(tmp_path, said=said, yes=False, replies={
            "one model for": "n", "Model for smart": "vendor/dear:high",
        })
        assert [line for line in said if "$2.00" in line]

    def test_a_failed_price_lookup_changes_nothing(self, tmp_path, catalog):
        catalog.fail = True
        said = []
        a = _collect(tmp_path, said=said, yes=False)
        assert a.native_model == setup_wizard.default_openrouter_model()
        assert not [line for line in said if "$" in line]

    def test_a_yes_run_asks_the_network_nothing(self, tmp_path, monkeypatch, catalog):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "k")
        _collect(tmp_path)
        assert catalog.calls == 0

    def test_a_subscription_is_asked_about_no_model(self, tmp_path, catalog):
        prompts, said = [], []
        _collect(tmp_path, prompts, said=said, brain="claude_code", native_provider=None, yes=False)
        assert not [p for p in prompts if "Main model" in p or "one model" in p]
        assert not [line for line in said if "$" in line]
        assert catalog.calls == 0


class TestThePrices:
    async def test_anthropics_come_from_the_shipped_list(self, catalog):
        models = await setup_wizard.listed_models("anthropic", timeout=1)
        shipped = {m.id: m for m in shipped_anthropic_models()}
        default = next(m for m in models if m["id"] == setup_wizard.default_anthropic_model())
        assert default["input_price"] == shipped[default["id"]].input_price_per_mtok > 0
        assert not [m for m in models if shipped[m["id"]].deprecated]
        assert catalog.calls == 0

    async def test_openrouters_come_from_its_list(self):
        assert await setup_wizard.listed_models("openrouter", timeout=1) == [
            {"id": "vendor/cheap", "input_price": 0.019, "output_price": 0.13},
            {"id": "vendor/dear", "input_price": 2.0, "output_price": 10.0},
            {"id": "vendor/free", "input_price": None, "output_price": None},
        ]

    async def test_a_failed_or_slow_fetch_is_no_list(self, monkeypatch, catalog):
        import asyncio

        from istota.llm import discovery

        catalog.fail = True
        assert await setup_wizard.listed_models("openrouter", timeout=1) == []

        async def slow(*_args, **_kwargs):
            await asyncio.sleep(30)

        monkeypatch.setattr(discovery, "fetch_openrouter_catalog", slow)
        assert await setup_wizard.listed_models("openrouter", timeout=0.05) == []

    async def test_an_own_provider_has_no_list(self, catalog):
        assert await setup_wizard.listed_models("local", timeout=1) == []
        assert catalog.calls == 0


#: (id, provider, main model, tiers)
_CHOICES = [
    ("the-defaults", "openrouter", None, {}),
    ("anthropic-defaults", "anthropic", None, {}),
    ("one-tier", "openrouter", "vendor/dear", {"fast": "vendor/cheap"}),
    ("every-tier", "openrouter", "vendor/mid", {
        "fast": "vendor/cheap", "general": "vendor/plain", "smart": "vendor/dear:high",
    }),
]


class TestEveryWayInWritesTheSameConfig:
    @staticmethod
    def _run(tmp_path, args, **kw):
        assert setup_wizard.run_setup(args, out=lambda *_: None, **kw) == 0
        return (tmp_path / "data" / "config" / "config.toml").read_bytes()

    @pytest.mark.parametrize("provider,model,tiers", [c[1:] for c in _CHOICES], ids=[c[0] for c in _CHOICES])
    def test_the_same_answers_give_the_same_file(
        self, tmp_path, monkeypatch, capsys, provider, model, tiers,
    ):
        from istota import apply
        from istota.lib import toml_write

        monkeypatch.setenv(f"ISTOTA_PROVIDER_{provider.upper()}_API_KEY", "a-key")
        flags = {f"native_model_{tier}": value for tier, value in tiers.items()}
        # The first two leave the browser container on, as the prompt defaults.
        yes = tmp_path / "yes"
        written = self._run(yes, _args(
            yes, native_provider=provider, native_model=model, profile=["browser"], **flags,
        ))

        asked = tmp_path / "asked"
        replies = {"First admin": "alice", "Main model": model or "", **{
            f"Model for {tier}": value for tier, value in tiers.items()
        }}
        if tiers:
            replies["one model for"] = "n"

        def answer(prompt):
            return next((reply for word, reply in replies.items() if word in prompt), "")

        assert self._run(
            asked, _args(asked, yes=False, user=None, native_provider=provider),
            input_fn=answer, getpass_fn=lambda _p: "",
        ) == written

        urls = {
            "anthropic": setup_wizard.DEFAULT_ANTHROPIC_BASE_URL,
            "openrouter": setup_wizard.DEFAULT_OPENROUTER_BASE_URL,
        }
        payload = {
            "user_id": "alice", "brain_kind": "native", "native_base_url": urls[provider],
            "native_api_key": "a-key", "profiles": ["browser"], **flags,
        }
        if model:
            payload["native_model"] = model
        web = tmp_path / "web"
        setup_wizard.write_container_setup(
            setup_wizard.answers_from_payload(payload), data_dir=web / "data", vm_dir=web / "vm",
            out=lambda *_: None,
        )
        assert (web / "data" / "config" / "config.toml").read_bytes() == written

        # `istota apply` and the role take the document itself.
        document = tomllib.loads(written.decode())
        plan, _sidecar = convert_role_input({"istota_plan": {"config": document}})
        plan_file = tmp_path / "plan.toml"
        plan_file.write_text(toml_write.dumps(plan))
        applied = tmp_path / "applied" / "config.toml"
        applied.parent.mkdir()
        monkeypatch.setattr("sys.argv", ["istota", "-c", str(applied), "apply", "-f", str(plan_file)])
        from istota import cli

        with pytest.raises(SystemExit) as exited:
            cli.main()
        assert exited.value.code == apply.EXIT_CHANGED, capsys.readouterr().err
        assert tomllib.loads(applied.read_text()) == document


def test_the_flags_reach_the_answers(tmp_path, monkeypatch):
    from istota import cli

    monkeypatch.setenv("ISTOTA_PROVIDER_OPENROUTER_API_KEY", "a-key")
    argv = [
        "istota", "setup", "--vm-dir", str(tmp_path / "vm"), "--data-dir", str(tmp_path / "data"),
        "--yes", "--user", "alice", "--brain", "native", "--native-provider", "openrouter",
        "--native-model-fast", "vendor/cheap", "--native-model-smart", "vendor/dear",
    ]
    monkeypatch.setattr("sys.argv", argv)
    try:
        cli.main()
    except SystemExit as exc:
        assert not exc.code
    document = tomllib.loads((tmp_path / "data" / "config" / "config.toml").read_text())
    assert document["brain"]["native"]["model"] == setup_wizard.default_openrouter_model()
    assert document["models"]["aliases"] == {
        "fast": {"openrouter": "vendor/cheap"}, "smart": {"openrouter": "vendor/dear"},
    }


def test_the_web_build_reads_nothing_outside_web():
    """The image builds the bundle from `web/` alone, and `vite.config.ts`
    loads the mock API whether or not it is used."""
    import re

    web = ROOT / "web"
    for name in ("vite.config.ts", "vite-mock-api.ts"):
        for spec in re.findall(r"""(?:from|import)\s+['"](\.[^'"]+)['"]""", (web / name).read_text()):
            assert (web / spec).resolve().is_relative_to(web), f"{name} imports {spec}"
