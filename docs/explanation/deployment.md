---
sidebar_label: Where Istota runs
---

# About where Istota runs

Istota runs in one way only: as a set of containers on a Debian 13 machine that does nothing else. On a server, that is the server, rented or your own, or a virtual machine on it. On a Mac, it is a virtual machine that the Mac app or the command line makes. This page explains why the machine has to be its own, what a VM does and does not protect on a Mac, and how to choose between the options.

## Why the machine is dedicated

The bot runs programs that a model chose to run. Each task therefore gets a sandbox, built with bubblewrap, that shows it one user's files and nothing of the databases, the credentials or other people's folders.

To build that sandbox inside a container, the container needs more permission from the machine than containers normally get. That is a fair trade on a machine that holds only Istota: someone who broke out would find nothing beyond what the install already had. On a machine with other services, the same permission would put those services at risk. [The daemon's container](../reference/stack.md#the-daemons-container) has the details.

This is also why there is no install for a workstation, or for Docker Desktop. Earlier releases had one, a single process with no sandbox, and it was removed. With one shape everywhere, the sandbox, the updates and the backups work the same on a Mac as on a server.

## Why images are built on the machine

A release is a signed tag, not a set of images in a registry. The machine checks the tag's signature and builds from that source. The price is a few minutes for each update, and disk space for two releases at once. In return, there is one thing to trust, the release key, and no registry account that could replace an image. The Mac app carries images with it so that setup works offline, and checks a signature on those too.

## What the VM is for on a Mac

macOS has no bubblewrap, so the sandbox needs a Linux kernel. The VM provides one, and keeps the bot's programs apart from the rest of the Mac.

That boundary has a direction. It protects the Mac from the VM: the workspace folder is the only place on the Mac the VM can write, links in that folder that point elsewhere lead nowhere, and the VM cannot reach services on the Mac's loopback unless you open a port. It does not protect the VM from the Mac. Anything that runs as you on the Mac can already run commands as root in the VM, so a compromised Mac account is a compromised Istota.

Inside the VM, tasks are kept to their own user's folder by the sandbox, as on a server. The folder's own permissions do not do it, since every process in the VM can write anywhere in the folder.

One consequence is easy to miss. macOS checks programs you download with a browser, but files the bot writes arrive without the mark that triggers the check. Open a program from the folder only if you would run it without that check. [The local VM](security.md#the-local-vm) states the full trust model.

## What the VM takes from the Mac

The VM's memory and processors are upper limits, not reservations. An idle Istota uses very little processor time, and stopping the VM gives its memory back.

The disk works the same way. It is one file that starts small and grows towards its limit as Istota installs updates and stores data. An update builds the new release beside the old one, so the file grows most then. It grows into the Mac's free space, and a full Mac disk stops Istota, which is why an install asks for more free space than it uses on the first day. The workspace folder is outside that file, and your files there take space like any others.

A new VM gets the same modest size on every Mac, 4 CPUs, 4 GiB of memory and a disk of up to 40 GiB. It is the smallest size Istota is known to run at. Growing a VM later is easy and shrinking its disk is not possible, so starting small is the safer default.

A Mac also sleeps. Istota is paused with it, and nothing keeps the Mac awake for a task. Missed work runs once after waking when it is not too old. A Mac install can be [given a public address](../how-to/operate/reach-a-local-install-from-outside.md), for a phone or for text messages, and it answers there only while the Mac is awake. If you need the bot to be reachable, or to act on time, at any hour, a server suits you better.

## The Mac app or the command line

Both make the same kind of VM, from the same releases, with the same folder and the same backups. The app needs nothing installed first, brings the release with it so that setup downloads nothing, opens the web UI already signed in, and updates itself together with Istota.

The command line needs Homebrew and Lima, and builds the images in the VM. It is for people who want to run the VM from Terminal only, choose the release or the signing key themselves, or run a checkout of the repository. You can [move from it to the app](../how-to/install/move-a-command-line-install-into-the-mac-app.md) later.

## With or without Nextcloud

Istota does not need a Nextcloud. Without one, you chat in the web app, by mail or on a phone, and files are in the web UI, or on a Mac in Finder. The bot's calendars and its mailbox can be at another provider, over CalDAV, IMAP and SMTP.

With one, the bot becomes an ordinary user on it and uses the same protocols as other clients. It can answer in Talk, and work with the calendars and contacts that people share with it. People can sign in with their Nextcloud account. The workspace can be in the bot's Nextcloud files, so that people edit their files with the clients they already have.

The Nextcloud is always one you run yourself. Earlier releases ran one inside the stack, and no longer do.

## Read next

- [How to install Istota on a server](../how-to/install/install-on-a-server.md)
- [How to install the Mac app](../how-to/install/install-the-mac-app.md)
- [About Istota's security](security.md)
