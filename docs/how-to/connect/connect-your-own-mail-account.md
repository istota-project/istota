---
sidebar_label: Connect your own mail account
---

# How to connect your own mail account

This guide shows you how to let the bot read a mailbox of yours, for example at work or at home, and write from it if you want that. It is for everyone with an account. You need no terminal.

Connecting changes nothing in the mailbox, and mail that arrives there does not start any work. The bot looks when you ask it to, or when a job of yours does.

## Decide what the bot may do

- **Read only**: the bot can list, search and read mail. The server itself refuses any change.
- **Read and send**: it can also write mail from your address, reply, and mark messages. Mail to people you have not trusted waits for your approval first, unless [your settings](../chat/approve-or-discard-held-mail.md#have-less-mail-held) say otherwise.

What the bot reads can end up in its answer and in the history of the chat. In a shared room everyone sees the answer.

## Connect Gmail

Gmail needs no password here. [Connect Google](connect-your-google-account.md) in Settings > Connections, and choose an access level for Gmail. The mailbox is then there, under the name `gmail`. If sending is not offered, your operator has not allowed it.

To take it away again, disconnect Google on the same card, or lower the Gmail access, save, and choose Reconnect. Before the reconnect, nothing changes. **Disconnecting also discards mail that was waiting to go out from Gmail.**

## Connect another mailbox

You need the names of your provider's IMAP and SMTP servers, and your password. Many providers want an app password, which you make in your account there. Microsoft 365 and Outlook.com cannot be connected, because they take no password for this.

1. Open Settings > Email. Under Mail accounts, choose Add account.

   If there is no such button, your operator has turned it off.

2. Enter a label and a short name, such as `work`. The short name is what you and the bot call the mailbox. `bot` and `gmail` are taken.
3. Under "Incoming mail (IMAP)", enter the server, the user name and the password. Leave security, port and folder as they are, unless your provider says otherwise.
4. To let the bot write from this address, turn on "Allow sending", and enter the outgoing server and the From address. Leave "Save sent mail to" empty if your provider keeps sent mail by itself. Otherwise enter the name of your Sent folder.
5. Choose Add account.

The password is stored encrypted. The bot does not see it.

## Check that it works

1. Choose Test connection in the account's menu. It signs in and sends nothing.

   | It says | What to do |
   |---|---|
   | Passed, for each step | Nothing, the account works |
   | The mail server didn't accept that username and password | Check both. Perhaps you need an app password |
   | Couldn't reach the server | Check the server's name and the port |
   | Couldn't make a secure connection | Check the security setting and the port. The server's certificate must be valid for the name you entered |
   | It is on a private network | Only your operator can allow a server in the local network, with [`[private_hosts]`](../../reference/configuration/core.md#private_hosts) |
   | The test has not been answered after two minutes | Istota is perhaps not running. Ask your operator |

2. In a private chat, ask: "What is new in my work mail?" The bot names the account it looked in.

Say which mailbox you mean. Otherwise the bot looks in its own.

A folder with newsletters can also be [read as feeds](../records/follow-feeds.md#read-a-folder-of-a-mail-account-as-feeds). That starts only when you add the folder there.

## Change or remove an account

- **To change it**, choose Edit in the account's menu. A password you leave empty stays as it was.
- **To stop the bot for a while**, turn off Enabled there.
- **To remove it**, choose Delete. Istota forgets its settings and passwords, and **discards mail that was waiting for approval to go out from it**. The dialog says how many. Your mailbox stays as it is. If you made an app password for this, delete it at your provider too.

## Related

- [How to have a job watch a mailbox](../automate/watch-a-mailbox.md)
- [How to approve or discard held mail](../chat/approve-or-discard-held-mail.md)
- [Connected accounts](../../reference/messaging/email.md#connected-accounts)
