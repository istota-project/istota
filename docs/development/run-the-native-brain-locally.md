# Run the native brain locally

This page is for work on the native brain's loop: run it from a checkout, without the stack. [Setup](setup.md) has the general loop, and [Brain](../architecture/brain.md) the design.

The sandbox is Linux only, so on a Mac it is off here. A run on a Mac shows that the logic is right. It says nothing about isolation: check that on Linux or in the image ([Testing](testing.md)).

## Configuration

Copy `config/config.dev.toml.example` to `config/config.dev.toml`, which git ignores. It sets `kind = "native"`, turns the sandbox and the skill proxy off, and defines a user `dev`. The key does not go in the file. Export it as the provider's variable, `ISTOTA_PROVIDER_ANTHROPIC_API_KEY`.

To run without cost, use a local Ollama model instead; the example file has the provider table for it. Small models loop and call tools wrongly, which is useful for the loop detector and the JSON repair.

## One prompt through the loop

`scripts/native_repl.py` runs a prompt through `NativeBrain` with no executor, scheduler, Talk or database. The tools work in a temporary directory. It prints the events, the `BrainResult` and the `TaskUsage`.

```bash
# Offline: a scripted mock provider.
uv run python scripts/native_repl.py --provider mock \
    --script tests/native/fixtures/two_tool_turn.json "write and read a file"

# Offline: a recorded session through the real parser.
uv run python scripts/native_repl.py --provider replay \
    --fixture tests/native/fixtures/text_completion.jsonl --tools "" "summarize this repo"

# Against the provider in the dev config. Costs money.
uv run python scripts/native_repl.py -c config/config.dev.toml --provider live "..."
```

The mock script is a JSON array of assistant turns, and the script's docstring shows the shape. The test suite uses the same replay provider on the committed fixtures. `RecordingProvider` makes new ones from a live endpoint, with `ISTOTA_NATIVE_RECORD=1` and a real key. Read a new fixture before you commit it.

## The full task path

`-c` goes before the subcommand:

```bash
uv run istota -c config/config.dev.toml init
uv run istota -c config/config.dev.toml task "read README and summarize it" -u dev -x
```

## Compare the two brains

```bash
uv run python scripts/brain_shadow.py -c config/config.dev.toml \
    "read README and summarize it in one sentence"
```

It runs the prompt through both brains, each in a directory of its own, and prints how the text, the sequence of tool calls and the usage differ. It needs a signed-in `claude` and a real key. The brains cut context differently and have different tool schemas, so the outputs never match exactly. A large difference in the text, or in the order of tools, is worth a look.
