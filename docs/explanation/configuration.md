---
sidebar_label: Configuration
---

# About configuration

Istota keeps its settings in two places. `config.toml` describes the install: which services it is connected to, how much it may do at once, where its limits are. The database describes its users: their names, time zones, folders, briefings and passwords. This page explains the split, and which one wins where both say something.

## Why there are two

The two have different owners. An operator writes `config.toml`, seldom, and a change means a restart. A user changes their own settings, often, in the web app or by asking, and expects them to work at once. A file that both edited would need the operator for every change of time zone, or would give every user a hand in the limits of the install.

It also keeps the file safe. No task can see `config.toml`, and on the stack the services can only read it. So nothing that a task does, whoever steered it, changes the limits that the task runs under. The Configuration page in the web app does not write the file either: it leaves a request, and the machine outside the containers checks and applies it.

## Which one wins

For a user, the database. A `[users.<id>]` table can still describe one, and `istota setup` writes such a table for the first admin. It is a seed: it fills in a user who is not in the database yet. Once the user is there, a change in the file has no effect, apart from [linked folders](../reference/configuration/modules-and-users.md#usersid), because otherwise every restart would undo what the user had chosen since. An operator who wants to change a user does it on the Users page, with `istota user ensure`, or with a settings plan.

Shared briefing blocks work the same way. The entry in the file is copied into the database once, and the stored block is what runs from then on.

For the install, the file, with two exceptions. An environment variable that overrides a setting wins over it, and on the stack that is how credentials arrive: each is a file of its own, given to the program under the name of its variable. So a password that is in `config.toml` as well does nothing.

Some settings are a mix. The file says what users may choose from, and each user chooses within it. The mail approval policy is one: the operator sets a floor, and a user may be stricter and never weaker.

## Changes from the web

The web app talks to browsers, so it is the part of Istota that is easiest to attack. So it cannot write `config.toml` or restart the stack itself. It leaves a request, and a program on the machine takes it, checks that the result is a configuration Istota can start with, writes it and restarts. That way no change arrives half-written, each one is in the history, the other admins hear of it, and the earlier files are kept. It is not a wall around the settings: treat access to the web app's own container as access to the configuration.

An admin's session alone is not enough either. Each change needs a mailed code again, or their password where there is no mail, since a browser that was left open would otherwise be as good as a shell.

The page cannot change everything. Some settings have to agree with something outside the file, such as the address in the certificate, the mount of the workspace, or which containers run. Others would close the page itself, and leave nobody there to correct them. Those are changed on the machine.

## A plan as the source

Some operators would rather keep the settings in a repository than click. A [settings plan](../reference/settings-plan.md) holds the file and the users' settings together. It can be compared with the install, applied, and applied again without effect.

Two sources of the same setting get in each other's way: the next run of the plan would silently undo what someone changed on the page. A plan can therefore claim the configuration, and the page then shows it and does not change it. That is a choice, since a plan may as well be used once, to move settings over.

A plan is no backup. It says what the settings should be, and knows nothing of what has happened since: messages, files, sign-ins, passwords.

## When a value is wrong

A misspelled key or an impossible value is usually reported and ignored, and the default is used. Refusing to start would be worse, since the same file is read by the daemon, the web app and every command, and one typing mistake would stop them all.

The exceptions are settings where a guess would be unsafe. A mail approval floor that cannot be read stops the file from loading, because running with another one could send mail that somebody wanted held.

Since an ignored value is easy to miss in a log, the Configuration page and `istota apply` refuse a change that contains one.

## Read next

- [`config.toml`](../reference/configuration/index.md), with every setting
- [How to manage users](../how-to/operate/manage-users.md)
- [How to change the configuration from the web](../how-to/operate/change-configuration-from-the-web.md)
- [How to keep the settings in a file](../how-to/operate/apply-and-snapshot-settings.md)
