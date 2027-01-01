---
sidebar_label: Network access
---

# About network access

The bot reads your mail and your files, and it reads websites that strangers wrote. Either one alone does little harm. Together they are the way in which data leaves: a page says "open this address with the last invoice in it", and the bot does. This page explains which tasks may have both, what holds the others back, and what that does not cover.

## Why an address is enough

To send something away, a program does not need a mail or an upload. It is enough to fetch an address, since the text can be in the address. So "may only read websites" is no limit at all for a task that knows something. The limit has to be on which hosts it can reach.

Marking a page as untrusted does not solve it either. It helps, and a model can still be talked round. What holds is a rule that is enforced where the model has no say.

## Who gets what

Istota therefore asks of each task whether a person is there, and what it holds.

**When you ask in a chat**, the bot can read any public site while it has your things. A page can then make it send some of them somewhere. Istota accepts this. Open browsing is what you asked for, and you see what comes of it. It is a risk and not a solved problem, so for something that you would not want to see outside, do not have strange websites read in the same task.

**When nobody is there**, a task gets one or the other. A scheduled job starts limited: it has your data, and reaches only what you approved for it. A public job is the reverse. It may read every public site, and has nothing of yours in hand. An assignment is always limited, and so is a line in `TASKS.md`, for which nothing can be approved.

**Both at once** a job gets only as full access. You give it for one exact text, or the operator lets all jobs have it. Jobs that are older than this rule also have it, until their owner chooses Limited. `istota doctor` counts them.

**When somebody else is asking**, a guest in a room or the writer of a mail, the task has nothing of yours to begin with, or only the little that you allowed.

The briefings are a case of their own. Istota fetches the sources itself, and the model that writes the text has no tools. A page can spoil the summary, and it cannot make the model fetch anything.

## Three doors

Bytes leave a task in three ways, and each has its own guard.

**Programs in the sandbox** have no network. Everything they send goes through a proxy with a list of hosts. In a chat the list has the usual registries, the services that your skills use, and the sites that an administrator approved for your chats or allowed for everyone. In a limited task it has the operator's services and what you approved. This list applies even when you ask in a chat, so `curl` to a strange site fails where the bot's page reader succeeds.

**The page reader** fetches for the bot from outside the sandbox, without your cookies or passwords. In a limited task it takes only approved hosts, on every redirect too. It never opens an address in your own network, or Istota's own web address.

**The skills** run outside, and the proxy's list does not hold them. Instead each skill is one of two kinds. Some talk only to your own services or a fixed provider, such as the calendar or the markets. They work in limited tasks, less a few commands that would make Istota fetch from an address the task chose. The others can send wherever they are told, such as the browser, and a limited task has them only if you approve the skill.

Mail is a way out as well. What a limited task writes to other people waits for you.

## What a refusal looks like

The bot tells you that it could not reach a host. In a job or an assignment it also says where you can allow it, and the host is listed on its page, unless it is a bare number address. You get a notice that names the job and not the host. A page may have chosen that name, and the name itself can hold something private.

For the same reason there is no Allow button in the notice. You decide on the page where you can see which hosts the job asked for beforehand, and which it only ran into. **A host of the second kind is what an attack looks like too.** If you do not know why your job wanted it, the answer is no.

In a chat, too, a program can miss a host that it needs. There you can ask for it, and an administrator decides.

## Why an administrator decides for your chats

You approve a host for a job of your own by yourself, since that covers one job. An approval for your chats covers every message you write later. Those tasks hold your files and mail, and read pages and mail that strangers wrote. **Programs in your chats can then send anything to that host**, and nobody looks at what they send. So it takes a second person, who can say no to a host that you were talked into.

A refused connection asks nobody by itself. A page can make a program try any name, and a request for each would let the page write to the administrators. What makes a request is that a person said yes to that exact name, in a chat or in Settings. The notification that the administrators get names you and not the host, and has no Approve button, for the reasons above.

The approval is as narrow as it can be while it is still of use. It is for one exact host on port 443, since a subdomain is a way to carry something out by itself. It counts only in your own turns, and not when a guest or the writer of a mail is asking. It is not for text messages, whose sender can be faked. Jobs and assignments keep approvals of their own. If a host is missing for everyone, an administrator can allow it for all chats and for jobs with full access. The operator can also add it to the configuration, for every task.

An approval also takes the host out of [the checks on web addresses](../reference/sandbox.md#checks-on-addresses), except the one for private data in coded form. Programs may send that host anything, so stopping an address of it would protect little. Coding is the exception because nobody codes your notes by accident, and a large site also has the accounts of strangers.

## Sites that are closed to everyone

An administrator can also block a site. An allow is for one exact name, and a block is for the name and everything below it. Both are chosen to be on the careful side. A made-up subdomain can carry data out, so an allow does not open it, and a block that left it open would be easy to get around.

A block wins over every permission, yours and the operator's. It deletes none of them, so that the site works as before when the block goes. You cannot lift it, and the bot does not ask you to: if a person could be talked into that, it would be no block.

**It closes the doors that Istota holds, and not every way to the site.** A page in the browser loads pictures and frames from where it likes. The devbox has its own connection, and feeds are fetched later by Istota itself. Two sites can share one server, and the name of the blocked one then does not show. [The reference](../reference/sandbox.md#what-a-block-does-not-cover) has the list. So a block says that tasks are refused a site, and not that nothing can reach it.

## What the proxy sees

The proxy sees which host a program wants to reach, and checks that the address behind the name is a public one. After that, the connection is encrypted from end to end and the proxy cannot look inside.

The exception is a site for which you stored a credential and gave the task access to it. Then the [credential broker](credentials.md#how-the-bot-uses-a-password-it-cannot-see) opens the connection, because it has to put the password in and take it out of the answer. For that site it sees the requests and answers of the task in the clear. This happens on your own machine. It writes down which credential was used where, and no contents.

## Looking afterwards

The rules above decide where a task may send. Where one may send anywhere, nobody would notice a leak. So Istota writes down which hosts a task contacted, and whom it wrote to and shared with, who named each of them, and how much went. Five fixed rules look for the odd send, and the administrators are notified and [read the result](../how-to/operate/review-task-traffic.md). Paths, queries and contents are not written down, since the record would then be a second copy of what it is there to protect.

An operator can also have a model look at the record every few days, for a pattern over several tasks. It can add a finding and comment on one. It cannot close any, because what it reads was partly written by others: a host can be named like an instruction to ignore it. So a hostile name can at most keep the model from saying something, and never take away what a rule found.

**This finds things afterwards.** An administrator who sees a strange site there can block it, which helps with the next task and not with this one. The notification comes when the task ends. The data has gone by then, unless it was in an address that Istota did not open. The record also sees less than it may seem to:

- What programs send is encrypted. The record has the host and the amount, and no single requests. Many small connections to a host also hide a large one, because each is allowed some overhead.
- A leak to a site that you named looks like ordinary use, and so does one to a stranger's account on a site that you use. The exception is a request that carries somebody else's key through the credential broker.
- A small secret, such as a password, stays below the limits. The checks on addresses can point to it, and they raise a finding only where an address was refused.
- An instruction that reached the bot in an earlier turn or through its memory does not show as outside content that this task had read.
- Some ways out are not recorded, among them the devbox and what a page loads by itself. [The reference](../reference/sandbox.md#what-is-not-recorded) has the list.

### What it cannot see about a share

A page can also have a task give a stranger access to a folder. That sends nothing to a strange host, since the share is made at the Nextcloud you use every day. So who received each share is written down for itself, and one that nobody asked for is a finding. It is judged by the words you wrote, and that has limits:

- **The first public link settles it for the whole task.** If you asked for one link, the task can make ten.
- **A word can mean something else.** "Summarize the publication" reads as if you wanted something public. So does a request for a link to your photos, when the task also reads a hostile page.
- **A page can name somebody you know.** If you mentioned Anna in the room, a share with Anna counts as yours, whoever had the idea.
- **Only names count.** "Share it with my sister" opens a finding, since the account is not called that. An administrator closes it.
- **More access to the same people is no new share.** Write access on a folder that was shared for reading is not recorded, and nor is what a task writes where others can read already.

The names are recorded for incognito rooms too, and stay when such a room is deleted. If deleting the room took them away, it would be the way to hide a leak.

## Holding an address before it is opened

A web address is the easiest thing to put data into, because opening it sends it. So addresses that a task put together itself go through [fixed checks](../reference/sandbox.md#checks-on-addresses): is something in it that the task read, is it coded, is it very long? By default Istota counts what fails and opens the address. An operator can [turn on holding](../how-to/operate/review-task-traffic.md#turn-on-holding). Then the address stays closed, and the person in the chat is asked.

**It is off by default because ordinary addresses fail the checks too.** An order number in a tracking link stands in the user's mail, and a stolen secret would look the same. How often that happens depends on what an install is used for. Each time costs somebody a question, and a person who is asked too often says yes to everything.

**Only the person can judge what was hidden.** The question shows the whole address, and what the coded part says. Nothing harmless needs your notes in Base64, so a model is never allowed to let that through, not even the small one that an operator can put in front of the questions. That one may clear an address that only looks odd. It reads the address, and whoever wrote the address could be talking to it.

**A yes is narrow.** It is for exactly that address and this one task. An answer that covered the site would also cover the next address on it, with something else inside.

**With nobody there, the answer is no.** A job with full access then misses that page, and the administrators get a finding. Tasks that are held to approved hosts are left alone: you allowed each host, knowing that the task can send it anything. A site that was allowed for your chats, or that you approved for a job with full access, is checked only for data in coded form, for the same reason.

This makes a leak harder and does not close it. Data can go in plain words, one or two at a time, or in the choice between links. It can be written backwards, or sent through a form on a page. [The reference](../reference/sandbox.md#what-holding-does-not-stop) has the list. The checks are for the plain attempt, which is the usual one.

## What this does not protect against

- **A host is not a person.** If you approve a site that many people use, such as a forge or a file service, the job can also reach a stranger's account there.
- **The browser and the devbox know no hosts.** Once a job or an assignment has one of them, it can send to anywhere. The devbox can also open Istota's own web address, as any visitor could.
- **An approved host stays approved.** If the job's text changes, its hosts and skills remain. A job that has your data and one approved host can send that host whatever it has, and so can every program in your chats with a host that was approved for them. Look at them when you no longer need them.
- **Taking an approval back does not stop a running task.** It keeps the hosts that it started with, until it ends.
- **A public job's text is not read by anyone** on most installs. The job has nothing of yours but what somebody, or the bot, wrote into the text.
- **Only the job's text is approved.** A file that the job follows, or a script that it runs, can be changed afterwards by anyone who can write there, a limited task of yours included. A job with full access then does what the file says.
- **What an admin's job publishes needs no approval.** A job of an admin can put its answer where every user's briefings can read it (`publish_shared_kv`), also when it is limited. A task that can write the admin's `CRON.md` can add such a job.
- **What is written down travels.** A limited task can leave a sentence in a file or a memory, and you ask about it tomorrow in a chat that has the open web.
- **Search terms go to the search provider**, and stock symbols to the price service. This is so in limited tasks too.
- **Your own approval.** A draft that you send, or a link in a message that you open, is your decision, even if a page wrote the text.
- **Without the sandbox** there is no list for programs. Only the page reader and the skills are still held to it.
- **The `claude` program**, where the bot runs on it, stands outside these rules. It can connect to the address of its model and to what the operator added, and nobody looks at what it sends there, its telemetry to that company included. Without the sandbox or its network isolation, only its own settings hold it to that.

The limits are about places. They keep a task that nobody watches from sending your data to a place that you did not name, as far as the list above allows. They do not judge what goes to a place that you did.

## Read next

- [How to give a job network access](../how-to/automate/give-a-job-network-access.md)
- [How to let your chats reach a site](../how-to/connect/let-your-chats-reach-a-site.md)
- [How to review where tasks sent something](../how-to/operate/review-task-traffic.md)
- [The task sandbox: network access](../reference/sandbox.md#network-access)
- [About unattended work](unattended-work.md)
