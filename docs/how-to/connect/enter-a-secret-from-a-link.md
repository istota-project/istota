---
sidebar_label: Enter a secret from a link
---

# How to enter a secret from a link

This guide shows you how to give Istota a password, API key or token from your phone, without typing it into a chat. Istota sends you a one-use link to a form on its own web address, and what you type there goes straight to your stored credentials. It does not pass through the chat or the model.

You need a private room with Istota: a private Talk or web room, or your own WhatsApp chat. A link is never sent by SMS or mail.

## Ask for the link

Write what you want to store and for which site:

> I want to give you the password for my mailbox at mail.example.com.

The link comes to your private chat, also when you asked in a group. The message looks like this:

> Enter the password for `example_mail` (mail.example.com) here: https://istota.example.com/istota/secret?token=...
> It works once and expires at 14:15. I only send these when you ask for one.

If Istota says that it cannot send one, [the reason](../../reference/credentials.md#when-no-link-is-sent) says what is missing. Do not send the password in the chat instead.

## Check the link before you type

A link that asks for a password is also what a fraudster would send. Check three things:

1. **You just asked for it**, in your own words, in this conversation. Istota sends a link only as an answer to your own message, never from a scheduled job, an incognito room or somebody else's mail.
2. **The address is your Istota's**, the one where you open its web app. The link does not lead through another site.
3. **The form names your account and the site you meant.** The secret is only ever sent to that site.

If one of these is wrong, do not type anything. Choose Cancel this link, or leave the page.

Istota takes the name and the site from the conversation, so something it read while it worked for you, such as a web page or an attachment, could have led it to ask for the wrong one. The message and the form then usually say: "This link was requested partway through other work. Only continue if you asked to give me a password." Such a link can be right, if you did ask. A link without this line needs the same three checks.

Do not forward the link. Until it is used or expires, anybody who opens it can set this one credential, and nothing else.

## Enter the secret

1. Open the link. Opening it uses nothing up, so you can come back to it. You do not need to sign in.
2. Type or paste the secret, and the username if the form asks. For a credential you already have, an empty username keeps the old one.
3. Choose Save.

If a value is refused, the form says why. After five refused tries the link closes, and you ask for a new one.

A link that has expired, was used or was replaced by a newer one says so on its page. Ask again.

## If the browser is signed in as somebody else

The page says that the link belongs to another account. The link still works: open it in a private window, or sign out first.

## Check that it worked

Istota sends a notice, "Credential example_mail saved", with the time. If you get such a notice and did not save anything, delete the credential in Settings > Credentials, or tell Istota, and change the password at the site if it was a real one.

Then write your next message in the same conversation, and Istota can use the credential for that site. The task that sent the link cannot. In another room, or for a scheduled job, [give access first](add-a-credential.md#change-who-may-use-it). For a credential you already had, its access stays as it was.

## Related

- [Secret links](../../reference/credentials.md#secret-links)
- [About credentials](../../explanation/credentials.md)
- [Connecting Google from a chat](../../features/google-workspace.md#connecting-from-chat)
