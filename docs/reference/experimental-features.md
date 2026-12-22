---
sidebar_label: Experimental features
---

# Experimental features

Features that are in the release and switched off. They can change or go away in any release, and are switched on for the whole install, not for one user.

## Flags

| Flag | Switches on | What is unfinished |
|---|---|---|
| `money_tax` | `istota money lots`, and the same for the bot: the open lots of a security | It assumes US rules for the cost of lots, and a tax setup for each ledger |
| `money_wash_sales` | `istota money wash-sales`, and the same for the bot: sales that break the US wash-sale rule | US tax rules only: a window of 30 days, and securities that count as identical |

## Setting

In [`config.toml`](configuration/core.md):

```toml
[experimental]
features = ["money_tax", "money_wash_sales"]
```

It takes a restart. The default is an empty list. A name that Istota does not know is ignored, with a warning in the log.

## Checking

`sudo istota experimental list` prints each flag with `[on ]` or `[off]`, and then the names in the setting that this release does not know.

A command whose flag is off prints `feature '<name>' is experimental and not enabled on this instance` and exits 1.

## Used by

- [Money](modules/money.md#experimental-commands)
- [Experimental feature flags](../development/experimental-features.md), for contributors
