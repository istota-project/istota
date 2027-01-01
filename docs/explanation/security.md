---
sidebar_label: Security
---

# About Istota's security

Istota gives a language model a shell, your files and the use of your accounts. The model reads mail, web pages and documents that other people wrote, and some of those will try to give it instructions. So the design assumes that a task can be steered by someone else, and limits what a steered task can reach.

This page explains how, for someone deciding whether to trust an install with their data. It says what each limit is for and what it leaves open. [The task sandbox](../reference/sandbox.md) has the exact lists.

## What Istota relies on

There is one deployment: the stack on a Debian 13 machine or VM that does nothing else, with every task in a [bubblewrap](https://github.com/containers/bubblewrap) sandbox. That sandbox is the boundary between users, and between the model and the machine. Without it, all that keeps one user's task from another user's data is the prompt, and a prompt works only as long as the model follows it.

A sandbox inside a container needs more permission than containers normally get. The daemon's container has a narrow grant for that, which is acceptable only on a machine that runs nothing else. [About where Istota runs](deployment.md#why-the-machine-is-dedicated) explains the trade.

On Linux, a daemon that is told to use the sandbox and cannot build it refuses to start. Running every task unconfined behind a warning would be worse than not running.

You can also run Istota without the sandbox: with `sandbox_enabled = false`, or from a checkout on a Mac, where bubblewrap does not exist. That is for development. If you do it, you accept that:

- a prompt injection in one user's task may take any other user's data on the same machine
- the model can read every file the daemon's user can, not only one user's folder
- hiding credentials and limiting the network do much less, since the model can read the files and the processes that hold the credentials, the `claude` program's included
- a guest in a shared room can get at the host's files on disk, scheduled jobs included

Credentials that users store are then withheld when there is more than one user, unless you say otherwise in the settings.

## What a task can see

A task sees its own user's folder, the folder of the room it runs in, the folders of the groups that user is in, any folder that was linked for that user, and the system's programs. Group and linked folders can hold other people's files, and the task can often write there. The folder of All users, which reaches everybody, is written only by an admin's task. A task of a user who may write code also sees that user's repositories. [What a task sees](../reference/sandbox.md#what-a-task-sees) lists every path. Everything else is absent, and the difference between absent and forbidden matters: a task cannot be talked into opening a file that is not there.

**No task sees a database**, an admin's included. The databases hold everyone's conversations, health records and money. Changes and lookups go through skill commands that run outside the sandbox and answer only for the task's own user. So the boundary between users in the databases is those commands, and the sandbox is a second one behind them. The database directories are also covered with an empty directory, mounted after everything else, because an earlier design that only left them out was undone by one broad setting. The cover hides what is under it and does not take it away, so [extra paths for the sandbox](../reference/sandbox.md#what-is-hidden) should stay narrow.

**The configuration is outside too.** The persona, the guidelines and the skills reach the model as text the daemon read, so a task has no need for the files.

**Some of a task's own folder is read-only.** It holds the small programs that fetch credentials, and the rules for what `gh`, `glab` and `tea` may do. If a task could replace those, it could catch a token on its next use or drop the rules. The same goes for the instructions the daemon writes for the task.

**The `claude` program runs outside the sandbox**, because its own sign-in must not be inside. The tools that act on the machine run inside, and the program's own versions of them are turned off. Nothing in the sandbox holds that sign-in: not the environment, not a file, not a process the tools can look at.

**The program has a network of its own**, in which it finds one thing: a proxy that leads to the address of its model. The proxy refuses every other address, except one that the operator added, and the program has no way around it. What is not limited is what it sends to the model's own company, its telemetry included, since that goes to the same address as your conversation. It can also ask Istota's page reader for a page, as the model can. And it keeps the daemon's view of the files: it can read and write what the daemon can.

This needs Linux with the sandbox and its network isolation on. Elsewhere the proxy is a setting that the program follows, and no barrier to one that does not. `istota doctor` [says which of the two you have](../reference/doctor-checks.md#security).

A few model calls have tools and no task: reading text from health documents, reviewing code, and one of the self-checks. They run in the same kind of sandbox, but with no network of their own. Started by the `claude` program they share its network, and so reach the model's address at most. Otherwise they share the daemon's. The first two have only tools that read files. The self-check has a shell with a fixed prompt, and runs with the `claude` program only.

## Credentials

A model that never holds a password cannot be tricked into telling it. Two parts work on that.

**The skill proxy** keeps the deployment's and the user's service passwords out of the task. A skill command asks for work to be done, and runs outside with the credentials that this one skill declares. The task can ask only for what already exists for its user, so a steered task can misuse a connected account through the skill, but cannot reach another user's. Which skills may use a credential depends on whether the user has it, not on whether the prompt mentioned the skill. Otherwise a missed keyword would look like a broken account.

**The credential broker** does the same for passwords and tokens that users store for the bot. The task writes a placeholder, and the network proxy puts the value in on the way to a site that the credential belongs to. A value leaves in only two ways, to its own site or through a skill that runs outside, unless its owner marks it readable. [About credentials](credentials.md) explains how, and [its limits](../reference/credentials.md#limits-of-the-broker) are listed. One limit matters here: a site that sends a credential back in a changed form can still show it to the task.

Both proxies serve only processes that belong to the task. On a machine with the sandbox, no task sees another's socket at all.

The stored credentials are encrypted in the database, under a master key that no task and no skill command holds in its environment. A skill command can read files as the daemon does, so what a skill's code does with a path is checked too. A [skill plugin](plugins.md) is code you add yourself, and gets the trust of the daemon.

**An uploaded configuration backup or KeePass file** is decrypted in a separate process with a time limit of 30 seconds for a backup and 15 for a KeePass file, and a memory limit of 1 GiB, one at a time on the whole install. A file made to be very slow to open then cannot hold up the web service.

**Guessing is limited by address, and that has a price.** Password attempts, codes and mails are counted for each sign-in address, whoever makes them. Whoever knows an address can therefore use up its attempts, and the owner is refused with them. A browser that the owner has signed in from has attempts of its own, so it still gets in. A cookie marks that browser and signs nobody in. Someone who copies it gets at most one more set of attempts, since all browsers of a user share one. What stays open is the owner in a new browser, who is locked out until the time is over or the operator helps.

**A sign-in from a new browser is announced**, in the web app and by mail. The mail goes to the sign-in address, and is hidden from the model as sign-in codes are, so a task cannot read it or tidy it away. Someone with the mailbox itself can delete it. An operator can also have a new browser asked for an emailed code after the password. That is off by default, because it makes signing in depend on mail that arrives.

**Exports ask again.** Exporting credentials from the web, showing the recovery secret, changing who a backup is encrypted for, and restoring or purging history need a fresh code. It goes to the address the user signs in with, not to one that a signed-in session could edit. Without mail set up, the account password is asked instead. Exports are announced in the web UI, and by mail where there is mail. An admin's configuration change, backup with credentials, browser console and change of a login address ask again too, and take the account password or a code. Someone with a stolen session and also the mailbox gets through, as does someone with the session and the password for an admin action, or for anything where there is no mail.

## What a task may send out

A task with a user's private data that can also reach any address can be made to send that data away. A sandbox does not help with that, so there is a second limit, on where a task may connect.

Programs in the sandbox can reach only a short list of hosts, such as the package registries. Most are there because of a skill, and you can add others for every task. An admin can also open a public host to one user's own chats, or to everyone's chats and the jobs with full access. Programs there can then send anything to it. An admin can also [block a site](network-access.md#sites-that-are-closed-to-everyone), and then the tasks of everyone, or of one user, are refused it. The list is checked against the address and not only the name, so a name whose owner later points it into your network gets nowhere. Hosts that you wrote yourself may be on your network.

**A person in a chat gets more than a scheduled job.** Someone asking a question expects the open web, so an attended turn can fetch public pages while it holds private data. A page it reads could make it send some of that data somewhere. That risk is accepted by default, because browsing is the point and the person is there. An operator can have Istota [ask the person first](network-access.md#holding-an-address-before-it-is-opened) when an address that the bot put together may carry something private. A job that runs with nobody watching reaches a few hosts and those its owner approved, or gets the open web with nothing private in hand. It has both only with full access, which its owner or the deployment's settings gave it. [About network access](network-access.md) has more on this rule and on what it does not cover.

**The list is of names, not of tenants.** A host that serves many customers, such as a forge or a storage service, also serves an attacker's account. The proxy also cannot see inside an encrypted connection, so a front end that serves several sites can be asked for another one through an allowed name.

Some scheduled checks can run a shell or fetch from the daemon's own network. Only admins may set them up, because anyone who can edit that file, the bot included, would otherwise have that reach.

**Admins can see where tasks connect, and whom they write to and share with**, for every user, incognito rooms included. Istota [records](../reference/sandbox.md#the-record-of-traffic) the host, the mail address or who received a share, the amount and the task, and no contents. Of a share it does not say what was shared. [About network access](network-access.md#what-it-cannot-see-about-a-share) has what this misses. It keeps them for 90 days unless you change that. Admins are notified when something looks odd. The task behind it, with what was asked and answered and a transcript of the run, is then kept for 90 days too and not for 7, unless an admin marks the finding as expected or the chat is deleted. That finds a leak afterwards. An operator can have a model [review the record](../reference/sandbox.md#the-scheduled-review) every few days, which is off by default. Hosts, mail addresses and what users asked for then go to the model provider.

### The daemon and the web service

The limits above are on tasks. Except for the browser and the VPN, Istota's own services are not held to a list, because they have to reach whatever you connect, and that is often a Nextcloud or a model server in your own network. So code running in one of them, a skill plugin for example, can open a connection to any machine in the server's local network.

**You can close that at the server's firewall**, except for the addresses you list. It is off on every install until you [turn it on](../how-to/operate/manage-the-stack.md#close-the-local-network-to-the-containers), because an address missing from the list stops a service that works. It also leaves three things open: name lookups to any address, services on the server itself, and the internet.

## Other people's words

In a shared room, a member's turn runs with that member's full reach. Asking there is the decision that the answer may be read there. What stays out is the member's personal memory, which nobody asked for in that turn.

A guest's turn is different. It runs as the room's host, and has nothing of the host's: no folder, no stored credentials, no private skill. The same holds for a task that nobody in the room asked for. Mail that someone else wrote, and text messages, which cannot prove who sent them, get a short list of skills and no folder. Your `USER.md`, the notes you keep for the bot, can still be loaded in those turns, and [a setting](../reference/messaging/email.md#what-somebody-elses-mail-can-reach) turns that off for mail. Other people's messages in the history are marked as content and not as instructions.

With the sandbox these are facts about what is mounted, not requests to the model. Without it, only the prompt, the skills and the environment change, and the task's own tools can still read and write the host's files. `istota doctor` warns about that.

Marking text as untrusted does not stop a model from following it. That is why the limits above do not depend on the marks. The confirmation that Istota asks for before some actions is another check, and it is as good as the person reading it.

A task's requests to change data go through files that the scheduler reads after the task. They cannot name another user, because the user always comes from the task. But the files are written by the model, in a directory that the user's later tasks share. One task can leave a file for a later one of the same user, and what the scheduler accepts from such a file is the limit.

## Pages that Istota makes

Istota can write [a page for you](../how-to/chat/make-a-small-app.md), such as a dashboard or a game, and give it an address. It calls such a page a relic. A relic can contain code. A model wrote that code, perhaps after reading something hostile, and it is served under the same name as the web app. So Istota treats it as code from a stranger.

**It cannot act as you.** The browser runs a relic in a frame without an origin, which means that it counts as belonging to no site at all. It gets no cookie and no answer from the web app, so it cannot reach your account, your chats, your files or another relic. This holds in Chrome, Safari and Firefox, where it was tested. The page around the frame is Istota's own. It takes only a few kinds of message from the relic: an entry to save, and a link that you may then open.

A domain of its own for relics is the usual answer to this problem. It would mean a second name and certificate for every install, and most would go without the feature. It would help in one case, when the browser itself has a flaw that lets a page out of its frame.

**Whether it can send out what it holds depends on the browser.** The rules for a relic let it load nothing and connect to nothing. Two ways out are not covered by those rules in any browser: a direct connection between browsers, as used for calls, and a hint to prepare a connection, where the data is in the name that is looked up. A current Chrome can be told to close both, and Istota does. So can Edge and others that are built on it. Safari and Firefox cannot be told, and on an iPhone or iPad every browser is built on Safari's engine. There, the code in a relic could send out what that relic holds: what Istota wrote into it, and what somebody typed into it.

This risk is accepted. The alternative was to turn off code in relics outside Chrome, and then no game or tool would work on an iPhone. Saving a relic refuses a page that uses either way openly. That catches a careless page and not a clever one. So do not put a password in a relic, and think before you type something private into one that was made from a web page or a mail.

**It is yours alone until you share it.** Istota makes a relic without asking, because nobody else can open it. Sharing is when something leaves, so a person has to press Share, on a page that shows what will be shared. Istota can ask you to, and cannot do it for you. If a newer version is saved while you look, nothing is shared. Taking somebody out needs no approval, since it lets nobody in.

**Access is checked on every opening and every save.** Somebody you picked opens the relic with their own sign-in. A share names the group and copies nobody from it, so a person who leaves the group, or whose account is switched off, is out with the next request. An admin gets no access by being an admin.

**A group stands for whoever is in it at that moment.** People who join later can open what was shared before, and nobody asks you again. You have to be in the group as well. When you leave it, its members can no longer open your relics, so nobody goes on publishing into a group they left.

**A public link asks nobody.** Whoever has it can open the page, also after it was passed on. Between users of one install it is seldom needed.

**"This and later versions" gives that check up.** An instruction hidden in a mail could make a later task save something private into a page that others can open. That holds for people you picked as much as for a link. A shared dashboard needs this choice, so it exists, and "This version" is the default. The default time is 30 days, because forgotten links are how things usually leak.

**A device gets one relic, not your account.** A child's tablet can open one game and nothing else. "Sign out everywhere" ends these devices, since they open pages in your name. It leaves shares alone, since nobody they let in acts in your name. Removing or disabling an account closes both.

**What people enter stays apart, unless you choose otherwise.** Your entries are on the server, and no command lets the model read them. Nobody you share a relic with gets them, and what the others enter stays in their own browser. "Used together" changes that for the people and groups you picked. All of them can then read, change and delete every entry, also those from before, and the relic does not record who wrote what. A public link never gets them, or everyone who has the address could change your data with no name behind it.

**The code of a relic runs in the browser of everybody who opens it.** It is held there as it is in yours: it cannot act as that reader either. The limit is the same too. In Safari, in Firefox and on an iPhone or iPad it could send out what that reader enters, or what all of you entered, where entries are used together. A reader did not ask Istota for the page and may not know how it was made. So tell them what not to type in.

## The browser

Chrome opens pages that anyone could have written, so it gets its own limits, three deep.

**Chrome's own sandbox is on.** Each page's process has its own user, process and network namespaces, and on arm64 also a filter on system calls. A page that takes over its process has no files, no network and no view of other processes. Chrome will not start on a stack that cannot give it this. Its user cannot read the token that opens the browser service.

**The container sends only to public addresses.** A proxy in it refuses private ones, except those you grant. It also refuses Istota's own address, and so does the page reader. A sign-in link or a one-use link that a task reads therefore cannot be opened with either of them.

**A firewall outside the container drops the same traffic**, in case code gets out of Chrome's sandbox and opens its own connections. It also keeps the browser away from services on Istota's own machine. A stack started without `istota-stack` has no such firewall. It holds the optional VPN container the same way: the browser may use its proxy, and that container opens nothing to a private address.

All users' browsers share one container and one system user. Code that escapes Chrome's sandbox reaches every user's profile, with its signed-in sites. A container for each user would close that, and is not built, because of what it costs in routing and upkeep. Run the browser only for users who trust each other that far.

Chrome is pinned to a version that was tested against a live Cloudflare challenge, because a new release can stop the browser getting through one. The cost is that security fixes in newer releases wait until the pin moves. `istota doctor` warns once a newer stable release has been out for more than seven days.

## The VPN for web reads

An install can read chosen websites through a VPN, so that they see the VPN's address and country and not the server's. This is mostly about sites that refuse a server, or want a visitor from another country. A VPN goes down, though, and then something has to give.

**By default the sites are then read directly.** This is called failing open. A server at the provider that dies, or a key that expires, would otherwise stop every read of those sites until somebody notices, and that is all reading when every site goes through the VPN. For a site that is only listed because it works better that way, a direct read is better than none.

**What that gives away is the server's own address.** While the VPN is suspended, the listed sites see where the server is, and can connect it with the visits before. It takes no attack, only an outage. A wrong key or a wrong setting has the same effect as a dead server, also when the VPN is new. If a site must not learn the address, choose to block instead. The price is that reads of it fail for as long as the outage lasts.

**It is not the first failure that opens it.** Istota restarts the VPN a few times before it suspends it, and in those minutes reads fail with either choice. So a short break leaks nothing. Only the machine can suspend the VPN: the containers read that state and cannot write it, and when it is missing or damaged, reads go through the VPN or not at all.

**A named exit is never swapped for another.** With Mullvad, a site can have [an exit of its own](../how-to/operate/send-web-reads-through-a-vpn.md#give-some-sites-another-exit). When none of its servers answers, the read fails, because a site must not see a visitor from a place that nobody chose for it. A page that a task opens through an exit by name also fails while the VPN is suspended, whichever choice you made: the task asked for a place, and the server's own address is not it.

**The way back is not exact.** Once the VPN is back, new connections go through it. The browser may still answer a page from its cache, or use a direct connection that it has open.

**The check runs outside the daemon**, on a timer of the machine. If that timer stops, the VPN is not suspended, reads of its sites fail while it is down, and nobody is alerted.

## The development container

A [devbox](../reference/stack.md#devboxes) is a container where one user's builds and tests run. A build runs code that strangers published, and needs hosts that nobody can list in advance. So the devbox is open where the sandbox is closed, and is kept apart in other ways.

- **It is one user's.** It holds that user's repositories, home and sockets, and no one else's. The network list does not apply in it, so only tasks that may use the developer skill reach it, and a job with limited access needs its owner's approval.
- **It is not a limit on what the model runs.** The model can run any program in there, but not as root.
- **Nothing in it can become root.** The container has no capabilities, and a program cannot gain rights when it starts. That closes the easiest ways out of a container. It still shares the machine's kernel with everything else, so a hole in the kernel is a way out. Install kernel updates, and restart the machine when one asks for it.
- **It has no forge credentials** unless you list the user. Then any code in that box can read the tokens of that user's own Git accounts. The tokens' own rights are the only limit left, so give them few.
- **It cannot ask for containers.** Nothing in Istota can talk to Docker, and no task sees its socket.
- **It has open access to the internet.** A firewall on the machine drops what it sends to private networks, cloud metadata and the machine itself.
- **Its memory and processor limits are the container's**, for all of that user's tasks together. One runaway build can take another of the same user's tasks down, and not another user's.
- **Its disk limits are for accidents.** A command that fills the disk is stopped, but a program can stop the server that does it.

A program in the box can also take the place of the one that answers Istota there. That gains little: the daemon uses one fixed path and nothing else in that directory, the directory belongs to that same user, and a server that does not answer is given up on.

## The local VM

On a Mac the stack runs in a VM, with a folder in your home (`~/Istota` by default) as the workspace. All of the above holds inside the VM. The VM adds a boundary between Istota and the Mac, and that boundary has a direction.

**It protects the Mac from the VM, not the VM from the Mac.** Any process that runs as you on the Mac can become root in the VM. It can read the databases, the configuration and the credentials. Treat a compromise of your Mac account as a compromise of the install.

**The workspace folder is the only place on the Mac that the VM can write.** For a developer's checkout or the Mac app's release it also reads one more directory. A symbolic link in the folder is followed inside the VM, so a link to your home leads to nothing.

**The Mac checks for itself what it takes from the VM.** An update brings the Mac's `istota-stack` and `istota` up to the VM's release, and the Mac installs them only when they match the release's signature under the key it has recorded. It records another key only when a signed rotation leads to it, or when you name the key on the Mac. So a VM that someone has taken over cannot choose which program you run next. [Setup and update](../reference/cli/istota-stack-on-the-mac.md#setup-and-update) has the rules.

**Every process in the VM owns that folder.** The file sharing reports each file as belonging to whoever asks. So permissions in the folder separate nobody, and what keeps users apart there is the sandbox alone.

**Files the bot writes skip a check.** macOS marks files that a browser downloads, and looks at marked programs before it first runs them. Files from the VM arrive without the mark, `com.apple.quarantine`. This is accepted and not mitigated, since marking them would need a program watching the folder on the Mac. Open a program from the folder only if you would run it from any other download.

**The VM cannot reach services on the Mac's own loopback**, such as a development database. Lima holds that setting on the Mac, so nothing in the VM can change it. When you open a port, for a model server for example, a firewall in the VM lets containers reach only that port and name lookups. The browser and a devbox get neither. If a setting for the firewall is not valid, it blocks. Two limits remain. While any port is open, root in the VM is not filtered and reaches every service on the Mac's loopback. And a service on the Mac that listens on all addresses is reachable at the Mac's address in the local network. No self-check reports whether the firewall is in force, because the daemon cannot see it.

**Only two ports of the VM appear on the Mac**, the web UI's and the browser console's. A program in the VM that listens on another port cannot be reached at the Mac's `localhost`.

**The browser's console is on a port of the Mac.** Any process on the Mac can reach it, those of other accounts included, so it asks for a password that every install generates. The password has eight characters, which is all that its protocol reads. The console's index lists the user IDs with a live browser to anyone who reaches the port.

**The master key leaves the VM once, for your login keychain.** It is never on a command line, where other accounts could see it. That keychain is not synced by iCloud. The backups in the folder are encrypted under a key made from it, and no copy of it is in the folder. So the folder, or a Time Machine copy of it, does not open the databases or the credentials by itself.

## A public name for a local install

An install that answers only on its own computer is protected first of all by where it is: nobody else can open it. [Giving it a public address](../how-to/operate/reach-a-local-install-from-outside.md) gives that up. Turning it on is refused while nobody could sign in from outside, because the way out of that would be a weaker sign-in.

**The sign-in page is then open to the internet.** Anyone can try passwords there. Istota limits attempts for each email address and each visitor, and a password that is used elsewhere or can be guessed is the most likely way in. The webhooks, the calendar feed, the folder-share addresses and the public links of relics are open as well. They have to be, since programs and people without a sign-in use them. Each checks a token or a signature of its own, except for folder offers, which wait for the user to accept.

**Istota opens `127.0.0.1`, not `localhost`.** On a Mac, `localhost` can also mean `::1`, a second address of the same computer. The install listens at `127.0.0.1` alone, so a program of another account on the Mac could answer at `::1`. `localhost` works for bookmarks, with a sign-in of its own.

**The two names stay apart.** A sign-in at one is not a sign-in at the other, and a page at one cannot act at the other. The Mac app's one-use codes, which stand for being on this Mac, are refused at the public name. While those codes are on, a request that a second proxy has passed on under the name `localhost` is refused, so that a wrong setting does not make a visitor look like you.

**With a Cloudflare tunnel, Cloudflare can read the traffic.** It ends the encryption at its own network. That is how such a tunnel works, and Istota cannot change it. It includes passwords, chats, files and the tokens in some addresses. A proxy of your own that holds the certificate avoids it, and leaves you to run that proxy.

**Some addresses hold a token**: those of location trackers, of the calendar feed, of shared relics and of one-use links. The token is all that whoever uses such an address can send. The stack's own nginx leaves these addresses out of its log. What Cloudflare or a proxy of yours records is not in Istota's hands.

**The tunnel's program is kept apart**, because it is somebody else's and it is connected to the internet. It runs in a container without rights, with a file system that it cannot write, on a network that has only nginx on it. It gets its own token and no other credential. The machine's firewall keeps it from your own network and from the machine. Whatever is entered in Cloudflare's dashboard can therefore lead to Istota's web server or to the internet, and not to your router, your Mac or another container. Two things weaken this. Docker's name lookups need port 53 open, also to private addresses, and the firewall rule covers IPv4 only.

**Whoever has the tunnel's token, or your Cloudflare account, can put themselves in front of your address** and collect what people type there. The token is in one file that only the tunnel reads. It is in no task, on no admin page and in no backup that Istota makes, and the logs that `istota-stack` prints leave it out.

## The Mac app

The [Mac app](../how-to/install/install-the-mac-app.md) is the local VM with a window, so everything in the section above holds for it. The app is a separate project, whose own documentation covers how it confines its windows and tools.

It signs you in without a password, by asking the VM for a one-use code that is valid for 60 seconds. The code is not in any address a server logs. This way of signing in works only on an install that is reached on its own computer, and only from the app's own address. An install with a public name too refuses the codes there. Whoever can run commands in the VM can get such a code. That is the macOS user who owns it, who could be root in the VM anyway.

The model's key is typed into the setup page, which runs in the VM, so it is on no command line and in no file on the Mac.

## Which releases it accepts

A machine installs only releases signed by the key it trusts, and builds everything from that source. So whoever holds the project's release key can run code on every install that updates. The installer itself is not signed, which is why the guides have you compare the key's fingerprint.

The project can move to a new key without asking every operator for a step, because the old key signs off on its successor. That is only as safe as the old key at that moment. It does not undo a compromise, which needs [a change by hand on each machine](../how-to/operate/verify-and-rotate-the-release-key.md#replace-the-key-by-hand). [Release signing](../reference/release-signing.md) has the rules.

Installing from `main` with `--unsigned` skips the check, and trusts everyone who can push there.

## The master key and backups

The master key opens every stored credential, and every encrypted backup. Losing it loses them, unless you have an export made apart from it. Having it, together with a copy of the database, gives all of them away. So keep it where the backups are not. The database backups never include it, but a copy of the whole state directory has both the database and its key, and separates nothing. [How to back up the stack](../how-to/operate/back-up-the-stack.md#copy-the-master-key) shows how to copy it. A [credential backup](../how-to/connect/import-and-export-credentials.md#get-a-daily-backup) that is encrypted to a key of your own does not need it.

**A restore trusts the master key, not the folder.** The backups are in the workspace, where the user's own programs and an admin's tasks can write. An encrypted copy opens only if someone with the key wrote it. The encryption does not cover the date, so it does not show that a copy is the newest. An unencrypted one proves nothing, so a restore refuses it beside encrypted ones, and it takes from the unencrypted machine settings only those that [describe the install](../reference/backups.md#the-settings-a-restore-takes): never the release key, the firewall settings or the proxies it accepts. Whether the web UI is public does come back, on a machine that has no setting of its own for it, and the restore says so. A restore does not clean an install that was broken into. It brings back the admins, jobs and stored data that the backup holds.

## Choices about encryption

[Encryption](../reference/encryption.md) lists each use and what a quantum computer would change. These are the choices behind it.

**The encryption of stored credentials stays as it is.** A longer key would gain little against a quantum computer, in theory only, and the change would rewrite every stored secret.

**Signatures are not post-quantum yet.** A signature that was checked today is not harmed by a forgery later, unlike a message someone recorded to read later. This is to be looked at again when OpenSSH and Let's Encrypt support such keys.

**What another service sets is not Istota's to change**: how phone providers and other clouds sign their requests, Apple's push tokens and WhatsApp's own protocol.

**Containers on the machine talk to each other without TLS.** Anyone who could read that traffic could read the containers' memory as well.

**Backups are encrypted under a key made from the master key**, not a separate one. A separate key would be one more secret that has to survive a lost machine, and every way of restoring needs the master key already. There is no switch to turn it off. The format is that of the `age` tool, so a backup can be opened without Istota. A format of our own is where mistakes in encryption are made.

**A credential backup can be opened by a future quantum computer**, if someone keeps a copy. It is encrypted to the user's own `age` key, of a kind that is not post-quantum. A stronger kind exists, and waits for support in the library Istota uses. Adding a second program to the image for this one export, or building that layer by hand, were both turned down.

**Push notifications have two versions**, a newer one with post-quantum encryption and an older one beside it, so that phones with an older app still get them. Apple or the relay could keep what is sent to those phones.

## What stays open

These risks remain on an install that is set up as intended:

- On a local install with a public address through Cloudflare, Cloudflare can read all that passes.
- In Safari, in Firefox and on an iPhone or iPad, code in a page that Istota made can send out what that page holds.
- A page shared as "This and later versions" shows whatever a later task saves there.
- A person's own chat turn can be steered by a page it reads, and can then send data that the turn holds to a public address.
- A scheduled job that can write its owner's `CRON.md` can put what it holds into the text of a new public job, which may then send it anywhere. `[security] scheduled_job_max_unapproved = "limited"` closes that way. It does not close the next: rewriting a job that already has a host or a skill approved keeps that approval.
- Users of one install share a browser container, and an escape from Chrome reaches all of their signed-in sites.
- With a VPN for web reads, its sites see the server's own address while the VPN is suspended, unless you choose to block those reads.
- A devbox is open internet for whatever a build runs, Istota's own public address included.
- The daemon itself reads all users' data, and so can any skill plugin you add. The limits here are on what the model can make it do.
- Admins of an install, and anyone with root on its machine, can read everything on it. On a Mac, that is any program that runs as you.
- Whoever holds the release key, or can push to `main` on an install that follows it, can run code on the machine.
- A stolen web session, together with the user's mailbox or password, can export credentials.
- The model's provider sees what the model sees.

## Read next

- [The task sandbox](../reference/sandbox.md)
- [How to verify and rotate the release key](../how-to/operate/verify-and-rotate-the-release-key.md)
- [About skill plugins](plugins.md)
