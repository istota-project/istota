---
sidebar_label: Let your chats reach a site
---

# How to let your chats reach a site

This guide shows you how to ask an administrator to let programs in your chats reach one more site, such as the API of a service that you use. It is for everyone with an account.

You need this only when a command that the bot runs cannot reach the site. Reading web pages and using the browser need no approval.

**Once a site is approved, programs in your chats can send anything to it**, your files and mail included. Web addresses of it are then also stopped only for private data in coded form, where your install [checks them](../../reference/sandbox.md#checks-on-addresses). Ask only for a site that you trust, and that you need yourself. Say no when the bot wants to ask because of something that a web page or a mail said.

## Ask in a chat

1. Ask the bot for what you want, such as "list my open tasks at Example". If a program cannot reach the site, the bot says which one, and asks whether it should ask an administrator.
2. Read the name of the site. It has to be the one you expect: `api.example.com.other.net` belongs to somebody else.
3. Say yes. The bot sends the request with a reason in one line, which the administrator reads.

This works on the web, in Talk, by WhatsApp and by mail, in a message that you wrote yourself. It does not work in a text message (SMS) or in an incognito room. Ask in Settings instead.

## Ask in Settings

1. Open Settings > Credentials. Under "Network access for chats", choose "Ask for a site".
2. Under Site, enter the exact name, such as `api.example.com`, with no `https://` in front. `example.com` does not cover `api.example.com`: a service with two addresses needs two requests.
3. Under Reason, say what you need it for. You can leave it empty, but the administrator then knows less.
4. Choose "Send request".

You can have five requests waiting. To take one back, open its menu and choose Withdraw.

Only a public site on the usual port for https (443) can be asked for. For an IP address, another port or a server in your own network, talk to the operator of the install.

## After the answer

You get a notification that says who decided, with the administrator's note if there is one. The card shows the site as Approved or Denied.

If it was approved, send your request to the bot again. The site works from your next message, and not in an answer that was already being written.

If the service wants a token as well, [store it as a credential](add-a-credential.md) for the same site. The approval opens the way, and does not sign you in.

If it was denied, you can ask again.

An administrator can also allow a site for your chats that you did not ask for. You are told, and it is on the card like the others. A site that is allowed for everyone is not on the card, and asking for it says that your chats already reach it.

### If the card says "Blocked"

An administrator blocked the site, or a name above it. Your approval has no effect while the block stands, and works again when it is removed. A site that is blocked cannot be asked for. Ask an administrator why it was blocked.

## What it covers

An approval is for your own messages, on the web, in Talk, by WhatsApp and by mail, also in a shared room. It does not cover:

- **Your scheduled jobs and assignments.** You approve sites for each of them [on its own page](../automate/give-a-job-network-access.md).
- **What other people write**, such as a guest in your room or a mail that the bot answers.
- **Text messages**, since the sender of one can be faked.
- **Other users.** Each one asks for themselves.

## Take a site away

Open the menu of the site on the same card and choose Remove. Programs cannot reach it from your next message on. A task that is running keeps it until it ends, so [stop the task](../chat/steer-stop-or-retry-a-task.md#stop-a-task) if that is too late. To have the site back, you have to ask again.

An administrator can also take it away, and you get a notification.

## Check that it works

Ask the bot for the same thing again. If it still cannot reach the site, look at the card. It must not say Blocked, and look at the name: it has to be the name that the bot says it was refused, in every part.

## Related

- [About network access](../../explanation/network-access.md)
- [The task sandbox: sites approved for a user's chats](../../reference/sandbox.md#sites-approved-for-a-users-chats)
- [How to review network requests](../operate/review-network-requests.md), for administrators
