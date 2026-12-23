---
sidebar_label: Share a folder from your own cloud
---

# How to share a folder from your own cloud

This guide shows you how to give the bot one folder or file from your own Nextcloud, or from another server that can share with other servers, and how to end that. It is for everyone with an account. You need no terminal.

The server need not be the one that your install uses. The bot gets that folder and nothing else on the server.

## Share it

1. Open Settings > Connections. On the card "Shared with Istota", copy your "Federated sharing address". It looks like `alice@istota.example.com`.

   If there is no such address, your operator [has not turned this on](../operate/turn-on-folder-shares.md).

2. On your server, share the folder with that address, the way you share with somebody on another server.
3. Decide what the bot may do. **If you allow editing, the bot can change and delete the files in the folder**, on your server. It is refused a deletion until it says that you agreed. For replacing a file there is no such question.

## Accept it

The bell says that a folder was shared with you. Until you accept, the bot can reach nothing in it.

1. Choose Review, or open Files > From other servers.
2. **Check who sent it.** "Not signed" means that anyone could have sent the offer in that server's name. "Signed by server" proves the server, not the person. Accept only what you expected.
3. Choose Accept. "Let scheduled jobs use it" is off. Turn it on only if a job or a briefing of yours needs the folder.

The folder is now under Files > From other servers, where you can open it and download files up to 64 MB. The bot can use it from its next task on.

To refuse an offer, choose Decline. The server that sent it is told. An offer that you leave alone goes away after 14 days, unless your operator set another time.

## Check that it works

Ask: "Which files are in the shared folder?" The name of the folder on the card, such as `share:7`, is what the bot uses.

| What happens | What to do |
|---|---|
| No offer arrives | Compare the address letter by letter. A wrong one can look accepted on your server |
| Your server says that it cannot find Istota | Tell your operator. A server remembers a failed attempt for some minutes, and a successful one for a day |
| Accepting is refused because tasks run without a sandbox | Your operator has to repair that first |
| "Not reachable" on the card | Your server did not answer. Istota asks again the next time the folder is used |
| The bot may not write | The share is read-only. Change it on your server. Istota sees it the next time |

## End it

Do one of these:

- **On your server, remove the share.** This is the surest way, because the access is ended there. Istota is told and forgets the folder.
- **In Istota, choose Remove** in the folder's menu on the card. Istota forgets its access and tells your server, which ends the share. If your server cannot be reached at that moment, look there whether the share is gone.

Files that the bot wrote stay in your folder. Copies that it made in your files in Istota stay too, and so does what it read in a chat.

## Related

- [Sharing over open protocols](../../reference/sharing.md)
- [How to work with files](../records/work-with-files.md)
