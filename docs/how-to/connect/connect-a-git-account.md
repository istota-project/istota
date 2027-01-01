---
sidebar_label: Connect a Git account
---

# How to connect a Git account

This guide shows you how to let the bot clone, push and open merge or pull requests with your own account on GitLab, GitHub, Gitea or Forgejo, and how to take that away. Two parts at the end are for the operator.

You need the permission to have the bot write code. Admins have it, and an admin [gives it to others](../operate/manage-users.md#let-the-bot-write-code-for-a-user). Without it, there is no Git accounts card in Settings > Connections, unless your operator lets your devbox use the account.

## Choose the account

The bot can do on the server what the token may do, and what it pushes or opens is under the account's name. If you want to tell its work from yours, make an account for it there and give that account only the projects it needs. Protect the branches that nobody should push to: the bot can push to any other.

The server needs HTTPS with a certificate from a public authority.

## Connect it

1. Open Settings > Connections. Under Git accounts, choose Connect next to GitLab, GitHub or Gitea/Forgejo.
2. Under Server URL, keep the address or enter that of your own server, such as `https://git.example.com`. For Gitea and Forgejo the field is empty, unless your operator has named a server. You can connect one server of each kind, and Gitea and Forgejo are one kind.
3. Choose "Create a token", which appears when the address is complete. It opens the right page on that server. Sign in there as the account you chose, make a token with the scope below, and copy it. It is shown once.

   | Server | Scope |
   |---|---|
   | GitLab | `api` |
   | GitHub | `repo`. Add `workflow` only if the bot is to change files of GitHub Actions |
   | Gitea and Forgejo | `repository` and `issue`, each set to "Read and write" |

   GitLab and GitHub have the scope filled in already. On Gitea and Forgejo, start a new token on that page, give it a name, and choose the two scopes yourself. If the page asks which repositories the token is for, "Public only" is not enough for private ones.

4. Paste it under Access token. If the form warns that your tasks can read the token, the server runs without the credential broker, so give the token as few rights as you can.
5. The other fields are optional:
   - Username is the account's name on the server.
   - Default namespace on GitLab, or Default owner on the others, is where the bot looks for a repository that you name without its owner.
   - Reviewer is who is asked to review what the bot opens. A person you name in a request comes first.
6. Choose Connect.

The token is stored encrypted, and the web app never shows it again. Your tasks may use the account in every room. To limit it to some, choose them [under Settings > Credentials](../../reference/credentials.md#access).

## Put your name on the commits

Choose Set next to Commit identity, and enter the name and email for the commits your tasks make, also in your devbox if you have one. Use an email that the server knows, or it does not show the commits as yours. Without this, a task chooses the author itself. They replace `user.name` and `user.email` in a repository's own Git configuration. Only its `author.name` and `author.email` are kept.

## Check that it works

Ask in a private chat: "Which merge requests are open in `example/widget`?" On the other servers, say pull requests.

| What happens | What to do |
|---|---|
| The bot says that no account is connected, or it finds only public projects | Look at the card. "Reconnect needed" means that the stored token can no longer be read, so enter it again. "No access" means that no room may use it: choose rooms in Settings > Credentials |
| The server refuses the token | It has expired, was revoked, or lacks a scope. Make another, then choose Edit and enter it |
| Not found, for a project that exists | The account is not a member of it, or the token was made for other repositories |
| The bot stops and asks whether the repository moved | It has a copy of a repository with the same owner and name from another server. If it is the same one at a new address, say that it moved. If they are two, the bot can have a copy of only one of them, so one needs another name |
| The form refuses the server's address, because it is on a private network | The operator has to [allow the server](#for-the-operator-a-server-in-your-own-network) |

## Know whose account a shared room uses

A task uses the account, the copy of the code and the commit identity of the person who asked for it. If two members of a room ask for the same change, they get two branches in two copies, each pushed and authored as the one who asked. A member without the permission gets no development work done there, and a guest never does.

Decide who asks, therefore, if a project is to have one author.

## Change or disconnect it

- **To change it**, choose Edit in the account's menu. A token you leave empty stays as it was. If you change the server's address, enter a token for the new one.
- **To disconnect it**, choose Disconnect. Istota forgets the token, and no new task gets it. **The token itself keeps working until you revoke it on the server**, so do that as well. What the bot pushed stays, and so do its copies of the code.

Without an account, the bot can still read public repositories. On Gitea and Forgejo that is only those of the server that your operator named.

## For the operator: a server in your own network

A server at a private address is refused until you allow its exact host name, and restart:

```toml
[private_hosts]
"git.example.com" = ["developer"]
```

If the host is in the table already, add `"developer"` to its line. The addresses in `gitlab_url`, `github_url` and `gitea_url` in [`[developer]`](../../reference/configuration/integrations.md#developer) need no line, each on its own port. They are also what the form suggests, so set them to the servers your users have. `gitea_url` is empty until you do.

A grant opens the host to the shell of the tasks of whoever connects an account there, on the port of that account's address. HTTPS is still needed.

## For the operator: replace a token from the config

If `[developer]` held a token when Istota first started with Git accounts, every admin and every user in `[devbox] forge_users` got an account with a copy of it. They all push under one name until each connects their own. A new value in the config reaches nobody.

1. Ask each of them to choose Edit, and to enter a token of their own.
2. To keep one shared account, make a second token on the server instead, and have each of them enter that. Do not rotate the old one, which ends it at once for everybody.
3. When nobody uses the old token, revoke it on the server.
4. Remove it from `config.toml`, or empty the credential `istota_developer_gitlab_token` or `istota_developer_github_token`. `istota doctor --only developer.forge_accounts` names a token that can go.

## Related

- [How to add a credential](add-a-credential.md)
- [`[private_hosts]`](../../reference/configuration/core.md#private_hosts)
- [How to run devboxes](../operate/run-devboxes.md)
