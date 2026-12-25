---
sidebar_label: Connect the iPhone app
---

# How to connect the iPhone app

This guide shows you how to sign in to the Istota app on an iPhone or iPad, by scanning a code or by typing the address of your install, and what to do when you lose the phone.

You need iOS 15 or later, and an install that the phone reaches over HTTPS with a certificate it trusts. An install that opens only on your own computer, at `localhost`, has to be [given a public address](../operate/reach-a-local-install-from-outside.md) first. The app cannot be used with an install behind a proxy that asks for a password, a client certificate or a login of its own first.

## Sign in with a code

This is the quickest way if you are signed in on a computer.

1. On the computer, open Settings > Devices and press "Show sign-in code". **Anyone who scans the code can sign in as you.** Show it only to your own phone.
2. On the phone, open the app and tap "Scan QR code".
3. Check that the address the app shows is your install, and tap "Sign in".

The code works once and for five minutes. Closing the window on the computer withdraws it. The window says "Your phone is signed in" at the end.

If it says that this server isn't set up for the app, the install has no public HTTPS address. The operator can [give a local install one](../operate/reach-a-local-install-from-outside.md), or set up [a server's](../operate/set-up-ingress-and-tls.md).

## Sign in with the address

1. In the app, type the address you use to open Istota in your browser, and tap Continue.
2. Check the address and tap "Sign in". Your install's sign-in page opens.
3. Sign in as you do in the browser.
4. On the page "Connect the Istota app", read the account's name and tap "Connect app". **Do this only if you started the sign-in in the app yourself.**

## If you lose the phone

Do all of this from another device. One step alone is not enough.

1. Change your password in Settings, on the Account section, under Security. This ends the sign-in on every device, this one too. If you have no password for Istota, ask an admin to [sign you out everywhere](../operate/manage-users.md#keep-someone-out-of-the-web-app) instead, also if you sign in with Nextcloud: a new Nextcloud password does not end the sign-in on the phone. If you use one, change it as well, or whoever has the phone may be able to sign in again.
2. Sign in again. In Settings > Devices, press Revoke beside the phone. It can then no longer send notes, recordings or your location.
3. In Settings > Notifications, press Remove beside it.

What the app had stored on the phone, such as your latest messages, stays there. Erase the phone with Apple's Find My if you can.

## Move the app to another install

**Let everything finish sending first.** Changing the server deletes what the phone has not sent yet: messages and drafts, quick notes, voice recordings and location points. The app lists it and asks before it goes on.

Open App settings in the app, at the end of the list in Settings, and choose to change the server. Then sign in as above. The app is connected to one install at a time.

If the phone had no connection when you did this, press Remove beside it in Settings > Notifications on the old install, or that install can go on sending it alerts.

## Check that it worked

The app shows your rooms, and Settings > Devices on the computer lists the phone once it has a token for notes, voice or location. If the app says "Could not connect", open the same address in Safari on the phone: what Safari reports there, such as a certificate error, is what has to be repaired. If Safari shows a login that is not Istota's, from a proxy in front of it, the app cannot get past it.

## Related

- [How to get notifications on your phone](get-notifications-on-your-phone.md)
- [The web app](../../reference/web-interface.md)
