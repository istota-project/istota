---
sidebar_label: Add a credential
---

# How to add a credential

This guide shows you how to give Istota a password, API key or token for a website or service, and how to decide where it may be used. You do this for your own account; nobody else's tasks can use what you store.

Two kinds of credential are entered elsewhere. A service that Istota connects to by itself, such as Google, Karakeep or ntfy, has a card in Settings > Connections. A credential of the install, such as the bot's mailbox, is [the operator's](../operate/manage-the-stack.md#replace-a-credential). [The list](../../reference/credentials.md) says which is which.

Do not type a password into a chat. It would stay in the history. If you are on your phone, [ask Istota for a link](enter-a-secret-from-a-link.md) instead.

## Store the credential

1. Open Settings > Credentials and choose Add credential.
2. Enter a name in lower case, such as `portal_token`. The bot sees the name, so make it say what it is for.
3. Enter the secret, and the username if the site needs one. For a site with two-factor codes, enter the setup key it shows, the one an authenticator app would take.
4. Enter the site, such as `https://portal.example.com`. The credential is sent to this host and no other. It has to match exactly: `example.com` does not cover `portal.example.com`. Under More options you can add hosts, and headers for a service that uses one of its own. The site can stay empty only for a secret that [tasks may read](#let-a-task-read-the-value).
5. Under Who may use it, choose All rooms or Selected rooms. Turn on Allow scheduled tasks only if a job needs it.
6. Leave Allow HTTP off. With it on, the credential can be sent where others on the way can read it.
7. Leave "Tasks may read the secret" off. See [below](#let-a-task-read-the-value) before you turn it on.
8. Save.

After saving, nobody can read the value again on this page, you included. Keep your own copy.

If the page says that access settings are saved but not enforced, or that tasks run without a sandbox, the protection described here is not in place on your install. Ask your administrator before you store anything important.

## Use it

Ask for what you want and name the credential:

> Get my open invoices from the portal with `portal_token`.

The bot writes a placeholder where the value goes, and the value is put in on the way to the site. For a page with a sign-in form it has the browser fill the form.

If it says that the credential was refused, the reason is a name such as `credential_not_granted`. [What each one means](../../reference/credentials.md#refusals) is listed. Fix it in Settings, then send your request again, since a task keeps the access it started with.

## Change who may use it

Open the menu of the credential:

- **Edit access** changes the rooms, scheduled use and HTTP.
- **Revoke access** ends all use. A running task is refused at its next request.
- **Edit** changes the value, site or other fields. Leave the secret empty to keep it.
- **Add a site** is there instead of Edit access when the credential has no site and tasks may not read it. After you save the site, you choose who may use it.

To remove the last site, revoke the access first, or let tasks read the secret.

"Allow all existing" gives every credential that has a site, or that tasks may read, access in all rooms and in scheduled tasks. Use it only if you want that for all of them.

## Let a task read the value

Some uses cannot work with a placeholder: a protocol other than the web, or a program that signs something with the key. For those, turn on "Tasks may read the secret". The site can then stay empty: the credential is only read, in the rooms you choose under Who may use it.

From then on, a task with access holds the value. A web page or a mail that misleads the bot during such a task can get it to send the value somewhere. So make a credential for this purpose alone, with the fewest rights the service offers, and limit it to one room.

## Let Istota make a password

Ask the bot to sign up somewhere or to change a password, and it can create one that it never sees. It is stored as `generated_` and a name, with access in the room where you asked. If the site gives recovery codes, the bot can save them too; you see them with Show recovery codes, after a confirmation.

Nobody has shown you such a password, so your only copy outside Istota is [an export or a backup](import-and-export-credentials.md). Make one.

## Remove or restore one

Delete removes a credential and its access. Retire does so for a generated one. This does not change the password at the site: if it may have leaked, change it there.

To undo it, open Recently deleted credentials and restore. Versions are kept for 180 days unless your administrator changed that. Restoring asks for a code from your mail. Set the access again afterwards, since it is not restored.

History shows earlier versions of a credential, without values. After a wrong edit, restore the version before it. Purge history deletes the versions for good.

## Check that it worked

The row shows the site and, under it, where the credential may be used. "No access yet" or "No site" with a warning means that no task can use it. "No site, only read by tasks" is right for a secret that you let tasks read. Then ask for something small in a room that has access, such as your account name at that site.

## Related

- [About credentials](../../explanation/credentials.md)
- [Credentials](../../reference/credentials.md#stored-credentials)
- [How to import and export credentials](import-and-export-credentials.md)
