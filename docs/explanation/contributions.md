---
sidebar_label: Contributions
---

# About contributions and why Istota takes no pull requests

Istota is open source, but it does not accept outside code. Pull requests are turned off on GitHub, and patches sent another way are not taken either. This page gives the reasons and says what you can do instead.

Istota was not flooded with bad pull requests. This is a choice made in advance, after watching what happened to other projects.

## Review costs more than code

Istota is a small project, and the time for it is limited. A pull request is the start of work for whoever maintains the project. Somebody has to read it, understand what it was meant to do, test it, discuss it, and then keep the result working for years after its author has moved on. Declining one politely takes time too. We would rather put that time into Istota itself than into running a contribution process.

Coding agents have made this lopsided. A change that once took an evening to write now takes minutes, and reviewing it takes as long as it ever did. This is no objection to such tools: Istota is developed with them. But it means that code is no longer the scarce part. As the founder of tldraw [asked](https://tldraw.dev/blog/stay-away-from-my-trash): "If writing the code is the easy part, why would I want someone else to write it?"

## Automated submissions

Many open source projects now get pull requests that were generated in bulk, by people who have not read the result and do not answer questions about it. Each looks plausible enough to need a review. In January 2026 tldraw [announced that it would close outside pull requests automatically](https://github.com/tldraw/tldraw/issues/7695) for this reason. In the same month curl [ended its bug bounty](https://daniel.haxx.se/blog/2026/01/26/the-end-of-the-curl-bug-bounty/), because of the generated and bad-faith security reports it attracted.

Rules against such submissions do not remove the work, since somebody still has to decide which ones break the rules.

## Malicious changes

Istota holds mail, health records, finances, location history and the credentials for other services. Its own code runs outside [the sandbox](security.md) that confines the model. One bad change that gets through could expose all of that on every install that updates.

A review does not reliably catch a change that was written to deceive:

- **xz, 2024.** A contributor did useful work for more than two years, became a maintainer, and then [put a backdoor in the releases](https://research.swtch.com/xz-timeline).
- **anacron, 2026.** Google's security team [reported a backdoor](https://www.openwall.com/lists/oss-security/2026/12/24/12) that had been in anacron for about a year. It was hidden in a fix for a bug, and the author of the fix had reported that bug. Nobody had to win anyone's trust first.

Matthew Garrett [writes about anacron](https://codon.org.uk/~mjg59/blog/p/anacron-was-backdoored-what-now/) that the maintainer is not to blame, that newcomers cannot realistically be asked to earn trust before they send a patch, and that there are not enough people to have every patch approved twice. He does not conclude that projects should close. For a project of this size with this kind of data, we do. We cannot promise to spot such a change, so we do not take the risk.

This does not make Istota safe by itself. We make mistakes of our own, and Istota depends on packages that other people maintain. It closes one way in.

## Other projects that decided this

The licence says what you may do with the code. It does not say that a project has to take changes back, and several well-known ones do not:

- [SQLite](https://www.sqlite.org/copyright.html) calls itself open source but "not open-contribution". Its reason is a legal one: it keeps the code in the public domain.
- [Ladybird](https://ladybird.org/posts/changing-how-we-develop-ladybird), a web browser, stopped taking public pull requests in June 2026. It says that a large patch no longer shows effort or good faith, that one well-disguised vulnerability is enough for an attacker, and that those who bring in a change should be the ones who answer for it.
- [Hono](https://github.com/honojs/hono/blob/main/docs/CONTRIBUTING.md), a web framework, limits pull requests to its maintainers.
- [Litestream](https://github.com/benbjohnson/litestream/blob/v0.3.8/README.md) began closed to code, because patches from others had contributed to its author's burnout on an earlier project. It has since opened again for small fixes.

As Litestream shows, such a decision can change. If ours does, this page will say so.

## What we lose

Most people who send a patch mean well, and many patches are good. Closing the door turns those away too, and some bugs will take longer to fix. Pull requests are also how many people get to know a project. We think the reasons above weigh more, but the cost is real.

## What you can do

- **Read it.** All of the code is public, with its tests and [notes on how it works inside](../development/internals/overview.md).
- **Change it.** The [EUPL-1.2](https://github.com/istota-project/istota/blob/main/LICENSE) lets you run a changed version and publish it as a fork, under the terms of the licence. The [development setup](../development/setup.md) is written for you as well.
- **Extend it.** Most additions need no change to Istota. You can [adjust a skill](../how-to/extend/adjust-a-skill.md), or write [a plugin](plugins.md) and publish it yourself. You need nobody's approval for that.
- **Report a problem.** Write to [istota@cynium.com](mailto:istota@cynium.com) about a security hole or a bug. Say which version you run and how to reproduce it, and leave out personal data and credentials. Please report a security hole there before you publish it.

GitHub issues and discussions are turned off too, so there is no public issue tracker. The address is for reports, and patches sent to it are not taken.
