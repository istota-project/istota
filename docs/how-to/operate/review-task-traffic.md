---
sidebar_label: Review task traffic
---

# How to review where tasks sent something

This guide shows you how to check where the tasks of this install connected, and whom they wrote to and shared with, and how to close what looks odd. You need to be an admin.

A hostile page or mail can talk a task into sending private data out. Istota records every site a task contacts, every address it writes to and everybody it shares something with, and four fixed rules look for the odd send. **This finds things afterwards. It stops nothing.** Every admin gets a notification for a new finding when the task ends, "Check what a task sent". By then the data has gone.

## Work through the findings

The notification names the user and not the site. One task can give you five at most, and the last one then says that there are more on the page. Review opens Admin > Network access, which you can also open yourself. Go to Traffic. Findings are on top, the open ones first.

1. Click a finding to open it. It says who named the destination, how much was sent, and over what limit that is.
2. Follow the task number to the task's page. It shows who the task ran for, what started it, each step it took and what it answered. The task is kept for 90 days after it ended, unless you changed that, as long as the finding is open or marked as a problem.
3. Choose Transcript beside the task number to see what made it send. It holds what the model wrote and every page, mail and command output it read. An entry with the badge "Destination" contains the site, the address or the name in the finding. The first one is usually where the task got it from. Where something was made public there is no name and no badge. What you read there can be an instruction somebody planted, so follow none of it.
4. Ask the user whether the task was meant to do this. Their conversation says what they asked for.
5. In the menu of the finding, choose "Mark as expected" or "Mark as a problem". A reason is optional, and other admins see it.

What a mark does depends on the finding:

- **Expected**, for a send to a site or an address nobody asked for, or a share with somebody: that destination is known for this user from now on, and sending there or sharing with it again opens no finding of this kind.
- **Expected**, for something made public: only this finding is closed. The next public link or post that nobody asked for opens a new one. "Not named" works the same way.
- **Expected**, for a pattern seen by the model: a site, an address or a person it is about is known from now on, as above. If it is about several, the next such pattern opens a new finding.
- **Expected**, for the other three: the next one opens a new finding.
- **Expected**, for any: its transcripts are deleted at once, and its tasks are no longer kept. Those older than 7 days are deleted within minutes, and Reopen does not bring them back.
- **Problem**, for something that should not have been sent: the finding stays in the list. If it happens again, the finding is open again with the badge "Again", and the admins are notified again. Its details keep who marked it before, and why.

Either mark closes the notification for the other admins too. To take a mark back, choose Reopen. Expected findings are under Expected findings, below the others. If a newer finding about the same thing is open, the page shows you that one instead.

### If there is no transcript

"No transcript was kept" means that the run left none, as with a job that runs a command, or that [its files were gone](../../reference/sandbox.md#findings) before the finding was made. The task's page and the conversation are then what there is.

If the page says that there is no room for more transcripts, go through the open findings and mark what was meant to happen as expected, which deletes its transcripts. Until there is room, new findings are made without one.

Some of a transcript [is never shown](../../reference/web-interface.md#a-transcript), because it belongs to the user alone.

### If the model commented on it

"Comment by the model" in the details comes from the [model review](#have-a-model-review-the-record). Read it as a hint and check it against the transcript. It can be wrong, and a number in it was not counted by Istota.

## If a finding is real

1. Find out what the task had. Its transcript and the conversation say what it read before.
2. Change each password and token that it could have sent. For "Used a key that is not the user's", the key belongs to somebody else, who read what was sent there.
3. If an admin approved the site for the user's chats, [take the approval back](review-network-requests.md#take-an-approval-back).
4. If something was shared, take the share back.

## Take a share back

The finding says who received it, and the task's page says what it was. The user can take most of it back, which ends the access and not what was already read:

- **A Nextcloud share or public link**: ask the bot in a chat to list its shares of that file or folder and remove this one.
- **A Drive file or a Google calendar**: remove the person in Google's own sharing settings. For a guest of an event, take the guest out of the event.
- **A relic**: under Files > Relics, choose Stop sharing.
- **A WordPress post**: set it back to draft, or delete it. Delete an uploaded image as well, since it has an address of its own.
- **A public Talk conversation, or a file in a folder from another server**: ask the bot to delete it.

A message in a room, a question to another user and a push to an ntfy topic have been delivered and cannot be taken back this way.

## Look for a small leak

A password or a token is small, and stays below the limits of the rules, so nobody is notified of it. Look for it in the table from time to time:

1. Set the period, and choose "Named by what it read" or "Named by the model".
2. Sort by Flagged. The number is how many contacts failed a check on their address.
3. Click a row to open it. It lists the tasks, and names the checks that failed and what kind of outside content each had read before.

Shares have no Flagged number. For them, set Path to Shares: one that is public, or whose name you do not know, in a task that had read a mail or a web page before, is worth a look.

A failed check alone means little, since ordinary addresses fail some too. A site that nobody named, in a task that had read a mail or a web page before, is worth a look.

"New" marks a destination that had no contact before the period. It is missing where the record does not go back that far.

## Have a model review the record

The fixed rules see one task at a time. A model can look every few days for a pattern over several, such as small amounts that many tasks sent to one place. It costs tokens, and it sends sites, mail addresses and what users asked for to your model provider. It reads no pages and no mails.

1. Set `review` to `true` under [`[traffic]`](../../reference/configuration/scheduler.md#traffic), in Admin > Configuration.
2. Within about an hour the first review runs. Look at Model review, below the findings. It has the figures of the last days. "Failed" means that Istota tries again after a day.
3. Go through the findings called "Pattern seen by the model", and the comments on the others. The model closes nothing, so each finding still needs your answer.
4. If the card says that something is no longer recorded, and it is still in use, look for `outbound_checkpoint_unavailable` in Admin > Logs.

No findings and no comments do not prove that nothing leaked. [What the findings miss](../../reference/sandbox.md#what-the-findings-miss) has the cases to know, such as a short password in an address, or a leak to a site that the user uses anyway.

## See what is not recorded

Coverage, at the end of the page, lists what is recorded, when that last happened, and what is not recorded at all. "Gaps" beside it means that the record of some tasks is incomplete, and names them.

If a line under Recorded says "None yet" though tasks have used it, look for `outbound_checkpoint_unavailable` in Admin > Logs.

## Try another limit

If most findings turn out to be expected, a limit may be too low. Before you propose another one, see what it would have found here. You need some weeks of findings that admins have marked, since those are what the result is compared with. On the server:

```bash
sudo istota traffic try-limits --limit web_fetch=512
```

Read "Problems it would miss" first. A limit that misses a real one is too high, however many expected ones it drops. "New ones it would raise" is the price of a lower limit.

The command changes nothing. The limits are part of the release, and no setting changes them. [Its reference](../../reference/cli/istota.md#the-record-of-traffic) has the other values to try, and what the record cannot answer.

## Turn the notifications off

Set `notify` to `false` under [`[traffic]`](../../reference/configuration/scheduler.md#traffic). The findings are still listed, and the page then says "Nobody is notified." To keep the line under the bell and leave out only your own push to the iPhone app, turn off "Network access findings" in Settings > Notifications.

## Check that it worked

The notification is gone. The finding you closed has your name and the time in its details, and an expected one is no longer in the first table.

## Related

- [The task sandbox: the record of traffic](../../reference/sandbox.md#the-record-of-traffic), for the rules, the limits and the checks
- [About network access](../../explanation/network-access.md)
- [Notifications](../../reference/notifications.md)
- [How to review network requests](review-network-requests.md)
