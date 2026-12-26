---
sidebar_label: Credentials
---

# About credentials

Istota reads mail, web pages and files that other people wrote, and any of them can contain text meant to mislead it. A model that holds a password can be talked into giving it away. So the aim of everything here is that the model does not hold it. It can use an account, and cannot tell anyone the password.

## Whose account it is

One question decides where a credential lives. If the bot signs in as itself, as with its own mailbox or Nextcloud account, the credential belongs to the install and the operator sets it. If the bot acts in somebody's account, it belongs to that user, is stored encrypted, and works only in that user's tasks.

Some services could be either. ntfy is a user's, so that each picks a topic and a server of their own. The calendar is the bot's: it has an account, and users share their calendars with it. No one has to hand over their own password.

## How the bot uses a password it cannot see

There are two ways, for two kinds of credential.

**For the services Istota knows**, a skill does the work. The bot asks for "the mail from Anna", and a program outside the sandbox signs in and returns the mail. That program is given the credentials it declared and no others.

**For everything else** there is the credential broker. The bot writes `{{cred:portal_token}}` where the token would go. The request passes through a proxy outside the sandbox, which puts in the value if the request goes to that credential's site, in a header that may carry it, and if you gave this task access. For any other site the placeholder is only text.

To put a value into an encrypted request, the proxy has to open the connection. It does that only for sites of a credential that the task may use, with a certificate that only the sandbox trusts. It then makes its own connection to the site and checks the site's certificate as usual. All other connections stay encrypted from end to end.

## What the bot can see

The bot sees the names of your credentials, their sites, and whether it may use them. It does not get the values, the two-factor secrets or the recovery codes. The username is kept back too, except for an account the bot has just made. There is one exception to this: an entry you marked "Tasks may read the secret", in the rooms where you gave it access. The mark gives up the protection of that entry's password and username, which is sometimes the only way to use it.

All of this depends on the broker and on [`enforce_reveal`](../reference/configuration/security.md). Both are on in a normal installation. Where an operator has turned one off, or Istota runs without a sandbox, a task can read the values.

The operator is another matter. Whoever runs the machine has the master key and could decrypt what is stored. Use an install whose operator you trust with these accounts.

## Who decides about access

You do, for your credentials. A credential without access is stored and nothing more. The bot can ask you for one, and can make a new password for the conversation you are in, but it cannot widen its own access.

A credential you add in Settings leaves out scheduled tasks unless you allow them, because nobody is watching when they run. An assignment, or a job that belongs to no room, is decided one credential at a time on its own page, because access for "all rooms" says nothing about work that runs in none. An [import from KeePass](../how-to/connect/import-and-export-credentials.md) is wider: it allows them for an entry it adds, and the preview says so first. It gives nothing to a credential you had added without access. Guests, tasks that nobody asked for, and tasks that answer somebody else's mail get no credential at all, whatever you set.

## What it does not protect against

- **Misuse through the front door.** A misled bot with access to your shop account cannot tell anyone the password, but it can use the account. Give access where it is needed, and no further.
- **A site that repeats what it was sent.** Istota removes values from the answers it passes on, but it cannot recognise every changed form.
- **A leaked session of yours.** Somebody signed in as you can use the bot as you. Exports and recovery codes ask for a code from your mail for that reason.

## Why a link instead of a chat message

A password sent in a chat stays in the chat's history, in Istota's, and with the company that runs the chat. A [link to a form](../how-to/connect/enter-a-secret-from-a-link.md) avoids all three. The bot asks for the link and does not get to see it.

The cost is that people learn to follow links that ask for passwords. So Istota's links keep to rules you can check. They come only as an answer to your message, lead only to your Istota's own address, and name your account and the site. A link that the bot asked for partway through other work says so, since it may have picked up the idea from something it read. The task that asked for the link cannot use what you enter, so a misled task gains nothing by asking.

What is left is the risk of every sign-in link: whoever opens it first can fill in the form. They can set that one credential and see nothing, and you get a notice.

## Why there are copies in different forms

The credentials in the database can be opened only with the master key. The database backups do not contain that key, because a copy of both together protects nothing. But then the loss of the key is the loss of every password. That includes the ones the bot made, which exist nowhere else.

An export and a scheduled backup do not depend on the master key. The backup is encrypted to a key that only you have, so that it can lie in a synced folder. This moves the responsibility to you: Istota cannot open it, and cannot help if you lose your key.

KeePass is the format of both because other programs read it. You can leave with your passwords.

## Read next

- [How to add a credential](../how-to/connect/add-a-credential.md)
- [Credentials](../reference/credentials.md)
- [About Istota's security](security.md)
