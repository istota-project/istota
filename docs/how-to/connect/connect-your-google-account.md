---
sidebar_label: Connect your Google account
---

# How to connect your Google account

This guide shows you how to let the bot use your Google Drive, Gmail, Calendar, Sheets, Docs or Contacts, and how to take that away again. It is for everyone with an account. You need no terminal.

## Choose what the bot may do

1. Open Settings > Connections. If there is no Google Workspace card, your operator [has to set it up](connect-google-workspace.md) first.
2. Choose a level for each service, and Save at the top of the page. A service that offers only "No access" is not allowed on your install.

| Level | What the bot can then do |
|---|---|
| No access | Nothing in that service |
| Read-only | Find and read everything there, in the whole account |
| Read and write | Create, change and delete too |

**With read and write, Istota does not hold a change back until you confirm it.** The bot is told to ask before it deletes or shares something, but it can make mistakes, and it reads text from other people. Start with read-only, and give more only where you need it.

Gmail is different in one way: mail to people you have not trusted [waits for your approval](../chat/approve-or-discard-held-mail.md), unless your rule for sending mail says otherwise. With Gmail at read and write, the bot can also label mail and move it to the trash. It cannot delete mail for good. It never reads [the sign-in codes and links that Istota mails you](../../reference/messaging/email.md#mail-the-bot-does-not-read).

With Gmail at read-only or more, you can also have [the mail under a Gmail label](../records/follow-feeds.md#read-a-gmail-label-as-feeds) in your feeds. That starts only when you add a label there. What is under it can then be read by every task that can read your feeds.

## Connect

1. On the card, choose Connect. The Mac and iPhone apps open your browser for this. If you are not signed in to Istota there, sign in, and it goes on to Google. Google asks you to sign in and to allow access.
2. Leave the boxes ticked for what you want to give. A box you clear is not given.

You come back to Istota, and the card says Connected, with what Google granted for each service.

### From a chat

If you have the bot in WhatsApp, SMS or Talk only, write "connect my Google account" in your private chat. You get a link that works once, for 15 minutes. The page names the account, the services and their levels. Continue to Google leads to the same question as above.

**Use the link only if you asked for it, and do not pass it on.** Whoever opens it first connects their own Google account to yours in Istota. A message in your chat says when Google was connected. If that was not you, disconnect as below.

Without a service chosen, there is no link. You get the address of the settings page.

## Check that it works

Ask in a private chat: "What is in my Google calendar this week?"

| What you see | What to do |
|---|---|
| "Reconnect needed" | Google has ended the connection, or you chose more since. Choose Reconnect |
| "partial" at a service | You left a box empty at Google. Choose Reconnect and tick it |
| The bot says it may not write | The service is at Read-only. Change it, save, and choose Reconnect |
| It asks you to reconnect every week | Your operator [has to publish the app](connect-google-workspace.md#make-the-oauth-client-at-google) at Google |

In a room with other people, the bot can use your Google account when you ask it something there, and everyone sees the answer. A request by a guest cannot reach it.

## Give it less

1. Choose a lower level for the service, and Save.
2. **Choose Reconnect**, and allow it at Google. Until then the bot has the old access, and the card still says Connected, with a note that your grant is wider than your choice.

## Take it all back

1. On the card, choose Disconnect. The bot loses the access, except that a task that is running can go on for up to an hour. Mail from Gmail that waited for approval is discarded. Gmail labels are not read into your feeds any more, and the posts you have stay.
2. **Go to [your Google account's connections](https://myaccount.google.com/connections)**, choose the app and remove its access. Istota's Disconnect deletes what Istota has. It does not tell Google. If you do this step alone, it ends the access as well, and the card asks you to reconnect.

What the bot made or changed at Google stays there. What it read stays in the chats, and files it copied stay in your files in Istota.

## Related

- [Google Workspace](../../reference/google-workspace.md)
- [How to connect your contacts](connect-contacts.md)
- [How to connect your own mail account](connect-your-own-mail-account.md)
