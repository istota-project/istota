---
sidebar_label: Choose a model for a room
---

# How to choose a model for a room

This guide shows you how to run one message, or every message of a room, on another model. Anyone can choose from the models that the operator offers. Changing the provider or the brain takes an admin.

In a room with several people, only its host can change the room's settings. The others see them.

## See what you can choose

Send `!models`. It lists the aliases with what each means now, and then the models you may pick. An alias is the better choice for a room: `smart` moves to a newer model when one comes out, and an exact model stays.

An admin can list everything a provider has with `!models all <provider>`.

## Use another model for one message

On Talk and web chat, start the message with `!model` and a name:

```
!model smart summarize this contract
!model opus:high check this proof
```

The part after the colon is the effort: `low`, `medium`, `high`, `xhigh` or `max`. If the model does not have that level, the nearest one it has is used. `!model default` runs the message on the install's default, whatever the room is set to.

## Set the room's model

Send one of these in the room:

```
!room model smart
!room model sonnet:high
!room effort high
!room
```

The last one shows what is set. `!room model default` and `!room effort default` go back to the install's default. Naming a model without an effort keeps the room's effort.

In web chat you can use the room's settings instead: Model, with a search field, and Effort.

The setting holds for everyone in the room, for messages sent from now on. It does not apply to mail that is threaded into the room, or to scheduled jobs and briefings that post there. A job takes [`model` in `CRON.md`](../../reference/files/cron-md.md#fields).

## Change the provider (admins)

A provider decides whose key pays, so only an admin can change it. This works in a room that runs on the native brain, for the providers that the operator listed:

```
!room provider
!room provider local
!room provider default
```

The first shows the choice. The room keeps its model if the new provider has it, and otherwise goes to that provider's default model. The reply says so. If the provider has no default model, the move is refused: choose both at once with `!room model local/qwen3-32b`.

## Pin the brain (admins)

```
!brain
!brain native
!brain default
```

The first shows what the room runs on and why. You can pin only what the operator listed in [`room_selectable`](../../reference/configuration/models-and-brain.md#brain), which is empty to begin with. A pinned room has no backup: when its brain is not available, a message fails and says why. Moving to a brain that names its models differently clears the room's model, and the reply says so.

`!brain` cannot be changed from SMS.

## If the choice is refused

- **More than one match**: the reply lists the candidates. Send the whole name of one.
- **Not a model you can pick**: ask an admin to set it for the room. A model that an admin set keeps running for every member.
- **"Room brain selection is switched off on this deployment"**: the operator has to list the brain first.

## Check that it worked

Send `!room` and `!brain`, then a message. In web chat, the line under the answer shows the model that ran.

## Related

- [What decides the model](../../reference/models.md#what-decides-the-model)
- [Commands](../../reference/commands.md#room-model-default)
- [How to choose a model provider](../connect/choose-a-model-provider.md)
