---
sidebar_label: Models and brains
---

# About models and brains

A task needs a model that thinks and a program that lets it act: that sends the prompt, runs the tools the model asks for, and decides what to do when the conversation grows too long. Istota calls the second part a brain. It has two, and you choose between them separately from the model.

## Two brains

**`claude_code`** runs Anthropic's `claude` program and leaves the loop to it. It is the default. It can be paid for with a Claude subscription, which the other cannot, and it works only with Anthropic's models.

**`native`** is Istota's own loop, and talks to a provider directly. That gives a choice of models, and control over what happens during a task: how context is cut, when the model is told that its turns are running out, what is recorded. It is always billed by the token, or runs on a server of your own.

Everything around the loop is the same. The prompt, the memory, the skills and the rooms do not depend on the brain. Both run their tools in the same [sandbox](../reference/sandbox.md), and neither lets a task see the credential that pays for the model. So moving from one to the other is a change of settings, not of the install, and it can be done for one kind of task at a time.

## Why the brains are not mixed by themselves

Choosing a brain decides which account pays and which company reads the prompts. Istota therefore takes neither as a detail that it may settle.

- A key by itself starts nothing. An Anthropic key on an install with a subscription does not begin to be billed, and a provider with a key is not used until a brain is told to.
- The native brain has no default provider. Without one it does not run, rather than sending your mail to a service you did not name.
- Only an admin can pin a brain or a provider to a room, and only from a list that the operator wrote. The list of brains is empty to begin with.
- A pinned room or job has no backup. Somebody chose that brain for a reason, often a private one, and a silent rerun elsewhere would undo it.

A backup for everything else is a setting as well. With `fallback` set, a usage limit on the first brain moves tasks to the second, which has other models and other prices. That suits an install where an answer matters more than which model gave it.

## Tiers rather than model names

Models are replaced every few months. A setting that names one is out of date soon, and it has to be found in every room, job and file that has it. A tier such as `smart` is a role. The catalogue knows which model fills it now, and a new model takes over with a release or as soon as the provider lists it.

A tier also has a meaning on every provider, so a task can move to the backup brain and still ask for the right kind of model. An exact name often has none there.

Name a model where the exact one matters: a job whose output you compared between models, or a room where a change of tone would be a surprise.

## Long tasks

A model reads the whole conversation at each step, and its window is limited. When a native task comes near the limit, the loop has the older part summarized and goes on with the summary. Something is lost each time, so it is done as late as is safe, and the newest part stays word for word. If a summary fails, nothing is cut, and it is tried again later. Going on without the lost part would give an answer that sounds sure and rests on nothing.

A window that is too small cannot be repaired that way. The instructions and the tool descriptions go with every request and cannot be summarized. A small local model can spend most of its window on them, which is the usual reason why one that chats well does badly as a brain.

`claude_code` does its own cutting, by its own rules.

## What a task costs

Caching decides more of the price than the length of the answer does. Each step sends the conversation again, and a provider that recognises the start of it charges a fraction for that part. Istota marks what can be cached where the provider needs marks, and keeps the start of the prompt the same for that reason. A low share of cached tokens on a native install usually means that caching is off for the provider.

[What a cost figure means](../reference/usage.md#what-a-cost-is) depends on the brain too. Work on a subscription has no price of its own, so none is shown.

## Read next

- [How to choose a model provider](../how-to/connect/choose-a-model-provider.md)
- [Models and providers](../reference/models.md)
- [Model and brain settings](../reference/configuration/models-and-brain.md)
