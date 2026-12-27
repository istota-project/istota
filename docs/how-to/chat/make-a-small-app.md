---
sidebar_label: Make a page or a small app
---

# How to make a page or a small app

This guide shows you how to have the bot make something that opens in a browser, such as a report, an itinerary, a dashboard or a game. It also shows how to open it on a phone or a child's tablet, share it, keep it current and remove it. The bot calls such a page a relic.

A relic opens at the address of your install. If the install answers only on its own computer, its relics open only there, until it has [a public address](../operate/reach-a-local-install-from-outside.md).

## Ask for it

1. Say what you want and what it is for: "Make a page with the plan for our trip, with the days, times and addresses", or "Build a game for practising syllables".
2. The bot answers with an address. Open it in a browser where you are signed in to the web app. It opens for you alone.
3. To change it, or how it looks, say what: "Add ten more words." It keeps its address and what was entered in it.

What you enter in a relic, such as a score or a list, is saved with it and is there on your other devices too. The bot cannot read it.

A page that is open on two devices does not follow the other one by itself. It says "Changed on another device" within about five minutes, when you come back to it, or when you enter something. Press Reload to see what was added there.

If it says "Not saved", keep the page open: it tries again by itself. If you close it before that, what is not saved is lost. A browser may ask first, but do not count on it, on an iPhone least of all.

A relic is one page that loads nothing from elsewhere. It cannot use the microphone or the camera, start a download, or open without a connection. Printing works. A link to another site shows you the address first and opens when you press Open.

**Do not put a password or another secret in one.** In a current Chrome or Edge, a relic cannot send out what it holds. In Safari, in Firefox and in every browser on an iPhone or iPad, code in the page could. What it holds is what the bot wrote into it and what is typed into it. In no browser can it reach your account, your chats or your files. [About Istota's security](../../explanation/security.md#pages-that-istota-makes) says why.

The bot cannot make one in an incognito room.

## Open it on your phone

In the iPhone app, open Files and choose Relics. The arrow at the top of a relic goes back to where you opened it. To open a relic in a phone's browser without signing in, use a link.

When you ask for a new page on WhatsApp or in Talk, the bot also sends a message with a link. If it did not, ask: "Send me a link that opens it on my phone." The link comes to your private chat, also when you asked in a group.

1. Tap the link on the phone. It works once and expires after 15 minutes. Opening it does not use it up.
2. Read the name of the page. If it is the one you asked for, press "Open on this device".

From then on this browser opens the page without a sign-in. It gets access to nothing else. Tapping the same link again in that browser goes to the page as well, until the link expires.

The page behind the link often says "This link was requested partway through other work". That is usual here, because the bot made the page first. Go on if you did ask for it.

If it says that the link belongs to another account, somebody else is signed in to the web app in that browser. Open the link in a private window, or sign out first.

## Put it on the home screen

Open the page on the phone with a link first, as above, also if you are signed in there. What the link let in is what the icon uses.

- **On an iPhone or iPad:** with the page open in Safari, open the Share menu and choose Add to Home Screen.
- **On Android:** with the page open in Chrome, open the menu and choose Add to Home screen.

Tap the icon once to see that the page comes up. It opens without a sign-in. The icon and the browser count as one device, so removing that device ends both.

## Add a tablet

This is for a device with no chat on it, such as a child's tablet. It gets this one page, and none of your account.

1. On a device where you are signed in, open Files > Relics in the web app.
2. Open the menu beside the relic, choose Devices and press "Add a device".
3. Scan the code with the tablet's camera and open the link there. Or copy the link and send it to the tablet.
4. On the tablet, press "Open on this device".

The dialog then names the new device and says that it can open this relic.

Whoever uses the tablet sees what you entered in the page, and can change it.

**Closing the dialog does not cancel the link.** Until it is used or the 15 minutes are over, whoever has it can add a device. To end it sooner, make another one for that relic: the new link replaces the old one.

Each device is listed under Devices in the relic's menu. Press Remove there to shut one out. A page that is open on it stays on its screen, and saves nothing more. "Sign out everywhere", in Settings on the Account section, and a new password for Istota shut out every device of all your relics.

## Share it with other people

1. In Files > Relics, open the menu beside the relic and choose Share. Or ask the bot to share it: it sends you a link to a page with the same choices, and **nothing is shared until you press Share there**.
2. Press "Open the page" and look at it. From Files it opens with your own entries in it, which the others do not get. From a link in chat it opens as they will see it.
3. Under "What is shared", choose:
   - **This version**: what is saved later stays private until you share it again.
   - **This and later versions**: the link shows whatever is saved there later, without asking you. That is right for a dashboard. Do not choose it for a relic that may get something private.
4. Under "For how long", choose 7 days, 30 days or "Until I stop it".
5. Press Share and copy the link. If you came from a chat, it is sent there too.

A link from chat is for the version it was made for. If the relic was saved again in between, the page says that it has changed and shares nothing. Ask for a new link.

**Anyone who has the link can open the page**, with no account, also when it was passed on. They do not get what you entered in it. What they enter themselves stays in their own browser, and does not reach you.

You can now ask the bot to mail the link to somebody. When you save a newer version of a relic that is shared as "This version", the list says that the shared one is older. Choose Share, then "Share the new version". The link stays the same.

### Stop sharing

Choose "Stop sharing" in the relic's menu, or tell the bot. The link never works again, and sharing the relic again makes a new one. A page that somebody already has open stays on their screen.

"Sign out everywhere" does not stop a share. Stop it by hand.

## Keep a dashboard current

A relic shows what it held when it was last saved. To have it follow your data, let a job save it again.

1. Ask for the page, and have it show the time its data is from.
2. When you like it, ask: "Refresh this page every morning at seven." The bot sets up a [scheduled job](../automate/schedule-a-job.md) that saves it under the same name.
3. Look at the job's access. Limited is enough when the numbers come from your own files. A Public job cannot save a relic.

A page that you have open says "Updated" when there is a newer version, within about five minutes or when you come back to it. Press Reload. Somebody with a shared link has to load the page again.

## Remove one

1. In Files > Relics, open the menu beside the relic and choose Remove.
2. Confirm. What was saved in it is deleted, and its devices and its public link no longer open anything. This cannot be undone.

You can also ask the bot. The file that the relic was made from stays in your files. "Reveal source file" in the menu shows it.

## Ask by text message

**The bot cannot make a relic when you ask by text**, unless you allow it, because a text does not prove who sent it. To allow it, open Settings > Preferences in the web app and tick `relics` under Text messages, which is there when you have a number. The link that opens a relic on a phone never comes by text. It goes to another private chat of yours, and without one none is sent.

## Check that it worked

Open Files > Relics in the web app. The relic is there with the time it was saved, how many devices open it and whether it is shared.

[Search](search.md) finds a relic by its title.

If the bot says that you have as many relics as the server allows, remove one first. If it says that it cannot make one in this conversation, ask in your own private room: a guest and an incognito room cannot make one either.

If a page does not open, it says why:

| The page says | Do this |
|---|---|
| "This opens only for its owner" | Sign in there, or ask the bot for a link that opens it on this device |
| "This browser can't open this page" | Update the browser. If it is up to date, open the address with `https://` |
| "This page's file is gone" | Ask the bot to save it again. What you entered is kept |
| "This link opens nothing" | The share has ended, or the address is incomplete. Share it again |

## Related

- [Limits of a relic](../../reference/configuration/core.md#relics)
- [Links that open or share a relic](../../reference/credentials.md#a-link-that-opens-a-relic)
- [About Istota's security](../../explanation/security.md#pages-that-istota-makes)
