---
sidebar_label: Connect a WordPress site
---

# How to connect a WordPress site

This guide shows you how to let the bot write and edit on your WordPress site, and how to take that away. It is for everyone with an account who has a login on the site. Nothing has to be installed there. A part at the end is for the operator.

## Choose the login

The bot can do on the site what the login may do. **Do not give it an administrator if it only has to write.** In WordPress, make a user for it with the role Author or Editor, or Contributor if somebody else is to publish. An administrator is needed only for users, settings and plugins.

The site needs HTTPS with a certificate from a public authority.

## Make an application password

1. Sign in to WordPress as that user and open Users > Profile.
2. Under Application Passwords, enter a name, such as `istota`, and choose Add. Copy the password. It is shown once.

This is not the user's normal password. You can revoke it alone.

## Store it in Istota

1. Open Settings > Credentials and choose Add credential.
2. As name, enter `wordpress_` and a short name for the site, such as `wordpress_blog`. Use lower case, digits and underscores.
3. As secret, enter the application password. As username, the WordPress login.
4. As site, enter the address, such as `https://blog.example.com`. If WordPress is in a folder, include it. The password is sent to this host only.
5. Under Who may use it, choose the rooms, and Save.

Add a credential of this kind for each site. If you have only one, you never need to name it.

## Check that it works

Ask in a private chat: "Which drafts are on my blog?"

| What happens | What to do |
|---|---|
| The site refuses the login | Use the application password, not the normal one. Some security plugins turn application passwords off |
| A permission is missing | The login's role does not allow it |
| The host is refused | The site is at a private address, or it redirects. Enter the address that the site ends up at, or see [below](#for-the-operator-a-site-in-your-own-network) |
| The connection fails | Check the address and the certificate |

## Know what asks first

The bot makes drafts and changes drafts without asking. It also uploads media without asking, and a file in the media library can be opened by its address at once.

It can also move drafts to the trash without asking. You can restore a post from there in WordPress, by default for 30 days.

For everything else that is public or hard to undo, it stops and shows you what it is about to do: publishing, any change to a published post, moving one to the trash, the title or text of media, deleting for good, users, settings, plugins. [The whole list](../../reference/wordpress.md#what-asks-first) has the exceptions. Istota refuses the action until the bot repeats it with a mark that you agreed. **The bot sets that mark itself**, so read what it shows you, and keep the role small.

If a change got lost on the way, the bot says that it does not know the result. It then looks at the site before it tries again.

## Add options pages and field editing

Only for sites with Advanced Custom Fields or Secure Custom Fields, and for a list of all sites in a network. A small plugin adds what WordPress has no interface for. It needs WordPress 6.9.

1. In a checkout of Istota's repository, build it:

   ```bash
   scripts/build-wordpress-connector.sh
   ```

   This writes `dist/istota-connector-<version>.zip`.
2. In WordPress, open Plugins > Add New > Upload Plugin, and upload the file. Activate it. In a network, do both in the network admin, for the whole network.
3. Ask the bot to "describe the blog again, without the cache". The answer says `connector: true`.
4. In each field group that the bot may use, switch on "Show in REST API".

To update it, build and upload it again. To remove it, delete it in WordPress. It stores nothing.

## Take it back

1. In WordPress, revoke the application password under Users > Profile. **This is what ends the access.**
2. In Istota, remove the credential under Settings > Credentials.

What the bot wrote stays on the site. If you made a user for it, WordPress asks what to do with its posts when you delete that user.

## For the operator: a site in your own network

A site at a private address is refused until you allow its exact host name, and restart:

```toml
[private_hosts]
"dev.example.internal" = ["wordpress"]
```

If the host is in the table already, add `"wordpress"` to its line. HTTPS is still needed. The stack has no setting for a private certificate authority, so give the site a certificate from a public one.

Do not add the host to `[security.network] extra_hosts`. The skill does not use that list, and every task's shell would reach the site.

## Related

- [WordPress](../../reference/wordpress.md)
- [How to add a credential](add-a-credential.md)
- [`[private_hosts]`](../../reference/configuration/core.md#private_hosts)
