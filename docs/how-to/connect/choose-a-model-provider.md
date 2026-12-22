---
sidebar_label: Choose a model provider
---

# How to choose a model provider

This guide shows you how to connect the install to the service that runs its models: a Claude subscription, an API key from Anthropic or OpenRouter, or a server of your own. You need to be an admin and to have a shell on the machine. On a Mac, run the same commands without `sudo`.

If you are not sure which one fits, read [about models and brains](../../explanation/models-and-brains.md). In short: a Claude subscription and an Anthropic key work with the `claude_code` brain, and everything else needs the `native` brain.

Setup can do all of this as well. Run [setup again](../operate/manage-the-stack.md#go-through-setup-again) if you would rather answer questions, but it puts settings that it does not ask about back to their defaults.

Each change to the settings restarts Istota, which interrupts running tasks.

## Store a key or token

You need this step in each of the first three sections below. Each one is a file on the machine, with the name that the section gives. There are two ways to write it.

**In the web app**: in Admin > Configuration, type the name in the filter to find its field. The keys of Anthropic and OpenRouter are in the `[providers]` section, and the subscription token is in `[brain.claude_code]`. Clear the filter before you change the settings below, then review and submit everything together.

**On the machine**:

1. Write a private file `key.json` with the name that the section gives:

   ```json
   {"secrets": {"istota_provider_openrouter_api_key": "<key>"}}
   ```

2. Store it and delete the file:

   ```bash
   sudo istota-stack put-files < key.json
   rm key.json
   ```

   Exit code 2 means that something changed, which is a success.

3. Istota reads it at the next start. Applying a change of the settings, as below, restarts it. If the settings are right already, run `sudo istota-stack down && sudo istota-stack up`.

## Use a Claude subscription

1. On any computer with Claude Code, run `claude setup-token` and copy the token.
2. [Store it](#store-a-key-or-token) as `claude_code_oauth_token`.
3. In Admin > Configuration, set `kind` to `claude_code` under `[brain]`, and `auth` to `subscription` under `[brain.claude_code]`. Then [review and submit](../operate/change-configuration-from-the-web.md#make-a-change). If Claude Code is not in the image yet, it is built in first, which takes several minutes.

Do not use `claude login` in the container. Leave `base_url` of the `anthropic` provider alone too: the token is only ever sent to Anthropic, so this brain cannot run with another address there.

## Use an Anthropic API key

This bills each token to your Anthropic account.

1. [Store the key](#store-a-key-or-token) as `istota_provider_anthropic_api_key`.
2. In Admin > Configuration, choose the brain:
   - To run Claude Code on the key, set `kind` to `claude_code` under `[brain]` and `auth` to `api_key` under `[brain.claude_code]`. A key alone changes nothing while a subscription token is there or `auth` is empty: Istota does not move an install to paid tokens without being told.
   - To run Istota's own loop on it, set `provider` to `anthropic` and choose a `model` under `[brain.native]`, and set `kind` to `native` under `[brain]`.
3. Review and submit.

For a gateway in front of Anthropic that takes an Anthropic key, add this to `providers`, the text field in the `[providers]` section:

```toml
[providers.anthropic]
base_url = "https://gateway.example.com"
```

It is the address without `/v1`. A gateway that accepts only a bearer token does not work with `claude_code`.

If this machine runs without the task sandbox, a command in a task can read the key. Use a key from a workspace with a spend limit there.

## Use OpenRouter

1. [Store the key](#store-a-key-or-token) as `istota_provider_openrouter_api_key`.
2. In Admin > Configuration, add this to `providers`, the text field in the `[providers]` section. Caching is off for OpenRouter unless you set it, and without it a model that needs marked cache points bills the whole prompt at every step.

   ```toml
   [providers.openrouter]
   prompt_caching = true
   ```

3. Under `[brain.native]`, set `provider` to `openrouter` and choose the `model`. OpenRouter's ids have the form `vendor/model`, such as `z-ai/glm-5.3-flash`. An id copied from Anthropic does not work there.
4. Set `kind` to `native` under `[brain]`.
5. Review and submit.

## Use a model server or a gateway of your own

Any server with an OpenAI-compatible chat API works, such as Ollama, LM Studio or vLLM. It needs a model that can call tools, and a context window that holds Istota's own instructions.

1. Make the server reachable from the machine that runs Istota. `localhost` in Istota's settings is Istota's container, not your computer. For a server on the same Mac, [open its port](../operate/manage-the-mac-vm.md#reach-a-service-on-the-mac) first; the address is then `http://192.168.5.2:<port>/v1`.
2. In Admin > Configuration, add a table to `providers`, the text field in the `[providers]` section. Pick an id of lower-case letters, digits and `_`:

   ```toml
   [providers.local]
   kind = "openai_compat"
   base_url = "http://192.0.2.10:8080/v1"
   api_key = ""
   models = [ { id = "qwen3-32b", context_window = 32768, reasoning = true } ]
   ```

   Give `context_window` its real value. Such a server often lists its models without one, and Istota then assumes 200,000 tokens and asks for longer answers than the server accepts.

3. Under `[brain.native]`, set `provider` to `local` and `model` to `qwen3-32b`. The model may not be in the list yet: choose "Other…" and type it.
4. Set `kind` to `native` under `[brain]`.
5. Review and submit.

The key of such a provider stays in `config.toml`, since only the built-in providers have credential files. Leave it empty for a server that needs none; `istota doctor` then warns that there is no key, which you can ignore. A gateway that speaks Anthropic's Messages API gets `kind = "anthropic"` and a `base_url` without `/v1`.

## Offer more than one provider

The native brain can hold several, for rooms and jobs that need another one. In `config.toml` it looks like this:

```toml
[brain.native]
provider = "openrouter"
providers = ["local"]
```

An admin then [moves a room](../chat/choose-a-model-for-a-room.md#change-the-provider-admins), or a job with `provider` in `CRON.md`. Set `default_model` on each extra provider, for a room that names no model.

To let people who are not admins choose from more models, list them in [`enabled` under `[models]`](../../reference/configuration/models-and-brain.md#models). Unset, that is Anthropic's models and the native brain's own.

## Give one user a key of their own

A user can pay for their own tasks with their own key, for a provider that the install already has. Only an operator can store it:

```bash
sudo istota secret ensure -u alice --service provider_keys --key openrouter --value-stdin
```

Paste the key, press Enter and then Ctrl-D. `STATE: created` or `STATE: updated` means that it is stored. From then on, requests to that provider in Alice's tasks carry her key. Work that Istota does for the install, such as the nightly memory pass, stays on the install's key. To go back, run `sudo istota secret remove -u alice --service provider_keys --key openrouter`.

## See new Anthropic models at once

Istota ships a list of Anthropic's models, so a new one appears with the next release. To see it as soon as Anthropic lists it, give Istota a key that it uses only for reading that list.

1. In the Anthropic Console, make a workspace with a spend limit of zero, and create the key there. Reading the list is free, so a key like this cannot cost you anything, even if somebody got hold of it.
2. [Store it](#store-a-key-or-token) as `istota_anthropic_listing_key` and restart, or enter it in Admin > Configuration, in the `[models]` section.

It goes to Anthropic directly and not through an outbound proxy, so it does not work on a machine that reaches the internet only through one.

## Move from the settings before providers

Before release 0.48.0 the native brain had its endpoint and key in `[brain.native]`. Those settings, and the old `anthropic_api_key` file, are still read, and a later release will stop reading them. `sudo istota doctor` names each one in use and what to write instead. [The old names](../../reference/models.md#names-from-before-providers) are listed.

The easy way is to [run setup again](../operate/manage-the-stack.md#go-through-setup-again). It fills in the old answers, writes the current form, and keeps the old file as `config.toml.pre-providers`. It leaves the old credential files alone.

If `[brain.native]` has neither a `base_url` nor a `provider`, set `provider = "anthropic"` and give that provider the key. That used to be the default, and there is none now.

**Going back** to a release before 0.48.0 needs a database backup from before the update. The database was changed for providers, and an older release refuses to start on it, because it would send rooms to another provider and bill another key. [Restore that backup](../operate/back-up-the-stack.md), and put `config.toml.pre-providers` back as `config.toml` before the older release starts.

## Check that it worked

```bash
sudo istota doctor --only models.cli_auth
sudo istota doctor --only runtime.native_brain
sudo istota doctor --only models.catalogue
sudo istota task "Hello" -u alice -x
```

The first line is about `claude_code` and the second about `native`; the one you do not use is skipped. Right after a change, `models.catalogue` can say that a provider's list has not been fetched. It is fetched within fifteen minutes. An answer from the last command means that the model and its credential work.

If the task fails with a message about the credential, the key is wrong or belongs to another provider. If it says that the model is unknown, list the ids with `!models all <provider>` in a chat.

## Related

- [How to choose a model for a room](../chat/choose-a-model-for-a-room.md)
- [How to run the native brain](../operate/run-the-native-brain.md)
- [Models and providers](../../reference/models.md)
