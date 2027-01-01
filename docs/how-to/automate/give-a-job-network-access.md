---
sidebar_label: Give a job network access
---

# How to give a job network access

This guide shows you how to decide what a scheduled job may reach on the internet, and how to take that back. It is for the owner of the job.

## Choose how much it needs

A new job is limited: it has your files and memory, and reaches no website until you name it. A job from before Istota had these limits is not: it has full access until you choose Limited, and its page says that it runs as it did before. A page that it reads can hold instructions meant for the bot. So give each job the first of these that is enough:

| Your job | Give it |
|---|---|
| Works with your files, calendar or feeds | Nothing. Limited is enough |
| Reads one or two websites that you know | Limited, with [those hosts](#approve-single-hosts-or-a-skill) |
| Searches or reads the open web, and needs nothing of yours | [Public](#let-it-read-the-open-web) |
| Needs both your data and the open web | [Full access](#give-it-full-access) |

## Approve single hosts or a skill

If the bot wrote the job, it usually lists what the job needs, and you only decide. Look in one of these places a minute later:

- **In web chat**, a card under the bot's answer, in a room of your own.
- **In your private Talk room or WhatsApp chat**, a link. It opens a page with the job's whole text. It works once and for a day, and without signing in, so do not pass it on. If the job has changed since, the link no longer opens, and the job's page has the request. A reply to the message approves nothing.
- **Everywhere else**, the bell, and the job's page under Settings > Scheduled jobs. It is at the top there, with "Needs your decision".

Then:

1. Read each name. Do you know the host, and does the job need it?
2. Choose Approve or Deny beside each. Approve all takes the whole list, and the job's wider access too if it asks for that. The page asks first and shows the text.

To add one yourself, open the job, go to Network access and use "Add a host" or "Add a skill". Write the bare name, such as `news.example.com`. `www.news.example.com` is another host and needs a line of its own.

**A site that an administrator blocked stays closed**, also when you approved it for the job. A blocked site is not listed as waiting for you.

**Some skills can send to any host.** The page warns about them. With such a skill, a limited job is not limited in what it can send.

Until you decide, a job that repeats runs with what it has. A job that runs once waits for you.

### Hosts under "Refused while running"

These were not asked for by the job. It was refused them while it ran, and a page that it read may have sent it there. **Add one only if you know why the job needs it.** Otherwise choose Dismiss.

### A service in your own network

Write the host with its port, such as `192.168.1.10:8080`. This is accepted only if your operator [allows that address for jobs](../../reference/configuration/core.md#private_hosts), or an admin stored a credential for it. The job's shell commands reach it, and its web reader does not.

## Let it read the open web

1. Open the job and find Network access.
2. Under Access, choose Public.
3. Read the job's text in the dialog and confirm.

The job now reads any public site and has none of your files, memory, credentials or notes. If it kept notes in a file, it cannot any more: leave it limited and approve its hosts instead.

**Its own text still goes along.** Anything private in the prompt can end up on a site it visits. On most installs a public job needs no approval, and the bot can write one. Read the ones that you did not write.

## Give it full access

1. Read the job's text. It is what you approve. **A file it follows or a script it runs is not part of that**: whoever can change the file can later change what the job does. For such a job, stay with single hosts.
2. Under Access, choose Full access.
3. The dialog shows the text again. If it warns about hidden characters, do not approve before you know where they come from.
4. Choose Approve, or Change access if your operator allows it without approval.

The job then has your data and every skill, your browser profile, and any public site. Its mail to other people no longer always waits: it goes by [your setting for outgoing mail](../chat/approve-or-discard-held-mail.md#have-less-mail-held). A page that it reads can make it send what it has. Web addresses of the sites that you approved for it are then stopped only for private data in coded form, where your install [checks them](../../reference/sandbox.md#checks-on-addresses).

## Let it send mail

A limited job's mail to other people waits for you. To have it follow your setting for outgoing mail:

1. Open the job. Under "Mail this job sends", choose "Follows my Sending mail setting", and save.
2. Under Network access, choose "Let it send mail", and confirm the text.

If that setting is "Never ask me", the job now writes to anybody without asking you.

## Let it use a stored credential

A job with a `room` uses your credentials as their own access says, in Settings > Credentials. A job without one has none until you approve it here:

1. Open the job. Under Credentials, choose "Add a credential", or Approve beside one that it asked for. A request is on this page only, not in the chat card or behind the link.
2. Read the job's text and the sites that the credential is sent to, and confirm.
3. Under Network access, add those sites if they are not there.

The job has the credential from its next run, and uses it without asking you. If the page says that you have no credential by that name, add it in Settings > Credentials first.

## When an approval ends

An approval for hosts and skills stays when the job changes. One for public access, full access, mail or a stored credential is for the exact text: change the text, and the job goes without it until you approve the new one. The job's page shows what changed. If your operator lets the access through without approval, nothing is asked.

A job that you rename or delete loses all of them.

## Take access back

1. Open the job. Under Access, choose Limited. If the page says that it could not write the file, the approval is gone all the same. To write `reach = "limited"` in `CRON.md` does the same, within about a minute.
2. Hosts and skills stay. Choose Remove beside each one under Approved that the job should lose, or take it out of `egress` in the file.
3. For mail, choose "Hold its mail again". For a credential, choose Remove beside it.

This counts for the next run. To end one that is under way, [stop it](../chat/steer-stop-or-retry-a-task.md#stop-a-task).

## Check that it works

Choose Run now and look at the answer. Then open the job again. If the job was refused a host, it is under "Refused while running". A job that repeats needs one run without a new line there.

An operator can see and change every user's approvals [on the command line](../../reference/cli/istota.md#network-access-for-scheduled-work).

## Related

- [`CRON.md`: network access](../../reference/files/cron-md.md#network-access)
- [About unattended work](../../explanation/unattended-work.md)
- [How to schedule a job](schedule-a-job.md)
