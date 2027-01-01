---
sidebar_label: Review task traffic
---

# How to review where tasks sent something

This guide shows you how to check where the tasks of this install connected and whom they wrote to, and how to close what looks odd. You need to be an admin.

A hostile page or mail can talk a task into sending private data out. Istota records every site a task contacts and every address it writes to, and four fixed rules look for the odd send. **This finds things afterwards. It stops nothing, and nobody is notified**, so look at the page from time to time.

## Work through the findings

Open Admin > Network access and go to Traffic. Findings are on top, the open ones first.

1. Click a finding to open it. It says who named the destination, how much was sent, and over what limit that is.
2. Follow the task number to the task's page. It shows who the task ran for, what started it, each step it took and what it answered. The task is deleted after 7 days unless you changed that, and the finding stays.
3. Ask the user whether the task was meant to do this. Their conversation says what they asked for.
4. In the menu of the finding, choose "Mark as expected" or "Mark as a problem". A reason is optional, and other admins see it.

What a mark does depends on the finding:

- **Expected**, for a send to a site or an address nobody asked for: that destination is known for this user from now on, and sending there again opens no finding of this kind.
- **Expected**, for the other three: the next one opens a new finding.
- **Problem**, for something that should not have been sent: the finding stays in the list, and what happens later is added to it.

To take a mark back, choose Reopen. Expected findings are under Expected findings, below the others. If a newer finding about the same thing is open, the page shows you that one instead.

## If a finding is real

1. Find out what the task had. Its page and the conversation say what it read before.
2. Change each password and token that it could have sent. For "Used a key that is not the user's", the key belongs to somebody else, who read what was sent there.
3. If an admin approved the site for the user's chats, [take the approval back](review-network-requests.md#take-an-approval-back).

## Look for a small leak

A password or a token is small, and stays below the limits of the rules. Look for it in the table:

1. Set the period, and choose "Named by what it read" or "Named by the model".
2. Sort by Flagged. The number is how many contacts failed a check on their address.
3. Click a row to open it. It lists the tasks, and names the checks that failed and what kind of outside content each had read before.

A failed check alone means little, since ordinary addresses fail some too. A site that nobody named, in a task that had read a mail or a web page before, is worth a look.

"New" marks a destination that had no contact before the period. It is missing where the record does not go back that far.

## See what is not recorded

Coverage, at the end of the page, lists what is recorded, when that last happened, and what is not recorded at all. "Gaps" beside it means that the record of some tasks is incomplete, and names them.

If a line under Recorded says "None yet" though tasks have used it, look for `outbound_checkpoint_unavailable` in Admin > Logs.

## Check that it worked

A finding you closed has your name and the time in its details, and an expected one is no longer in the first table.

## Related

- [The task sandbox: the record of traffic](../../reference/sandbox.md#the-record-of-traffic), for the rules, the limits and the checks
- [About network access](../../explanation/network-access.md)
- [How to review network requests](review-network-requests.md)
