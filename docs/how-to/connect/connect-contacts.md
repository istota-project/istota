---
sidebar_label: Connect your contacts
---

# How to connect your contacts

This guide shows you how to let the bot look up people in your address books in Nextcloud and Google, and add or change them. It is for everyone with an account. You need no terminal.

You can connect both. The bot then searches both, and says where each person was found.

## Share an address book from Nextcloud

1. Open Settings > Connections. On the Nextcloud card, choose Connect if it says that you are not connected.
2. Under Address books, choose a level for each one: Read-only, or Read and write if the bot may change contacts.
3. Choose Save at the top of the page.

If there is no card, or it shows no address books, share the address book in Nextcloud's own Contacts app, with the user that the bot has there. Ask the bot "which address books can you see?" and it names that user.

Only address books that you own can be used. Your user ID in Istota has to be the same as your user name in Nextcloud.

## Use Google Contacts

1. On the Google Workspace card, choose a level for Contacts, and Save.
2. Choose Connect, or Reconnect if you are connected already. Without that step nothing changes. [How to connect your Google account](connect-your-google-account.md) has the details.

If Contacts offers no access at all, your operator has to [allow it](connect-google-workspace.md#change-it-later). People whom Google collected by itself, "Other contacts", can be found but not changed.

## Check that it works

Ask: "What is Alice's phone number?"

| What happens | What to do |
|---|---|
| Nothing is shared | Do one of the two parts above |
| A person is missing | Try the beginning of the name. Google finds only beginnings of words |
| The bot says that a source failed | The answer covers only the rest. For Google, reconnect. If the bot says that the People API is off, tell your operator |
| It may not change a contact | The address book is read-only for the bot. Choose Read and write |

## Before you give it write access

The bot is told to ask before it deletes a contact or changes one that you made. Istota does not enforce that. Adding a contact needs no question. A change is made in the address book itself, so it reaches your phone too. Nextcloud and Google each have a way of their own to bring back a deleted contact for some time.

What stands in your contacts does not make anybody trusted. Mail to a person in them goes by [your rule for sending mail](../chat/approve-or-discard-held-mail.md), and waits for approval unless you trust that person or changed the rule.

## Take it back

- **Nextcloud:** set the address book to No access and Save, or remove the share in Nextcloud. The bot loses it at once.
- **Google:** set Contacts to No access, Save, and Reconnect.

Contacts that the bot named in a chat stay in that chat.

## Related

- [Contacts](../../reference/contacts.md)
- [How to connect your Google account](connect-your-google-account.md)
