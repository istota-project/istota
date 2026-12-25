---
sidebar_label: Connect Google Workspace
---

# How to connect Google Workspace

This guide shows you how to let the people on your install connect their Google accounts: Drive, Gmail, Calendar, Sheets, Docs, Contacts and Chat. It is for the operator, and is done once. Afterwards each user [connects their own account](connect-your-google-account.md). Nothing here gives Istota access to anybody's account.

You need a Google account that may create a project in Google Cloud, and an admin account in Istota. Personal Google accounts can be connected too.

## Set the limit

You decide the most that anyone may give the bot, for each service: nothing, read only, or read and write. Users choose within it.

**With read and write, the bot can change and delete a user's Drive files, events, documents and contacts without a confirmation step in Istota.** It is told to ask first, but nothing enforces that. Only mail is held, by the [rules for outgoing mail](../../reference/messaging/email.md#which-outgoing-mail-waits). To begin with, everything but Chat is read-only, and Chat is off. Leave it so unless somebody needs more.

## Make the OAuth client at Google

1. In the [Google Cloud console](https://console.cloud.google.com/apis/credentials), create or choose a project.
2. Enable the API of each service you will offer: Google Drive, Gmail, Google Calendar, Google Sheets, Google Docs, People (for contacts), Google Chat.
3. Under Google Auth platform > Branding, enter the app's name and the contact addresses.
4. Under Audience, choose:
   - **Internal**, if everyone is in your own Google Workspace organization.
   - **External**, for all others. While the app is in Testing, add each person under Test users.
5. Under Data Access, add the scopes you will offer, from the [table](../../reference/google-workspace.md#scopes).
6. Under Clients, create a client of the type Web application. As its authorized redirect URI, enter this with your hostname. It has to match exactly:

   ```
   https://istota.example.com/istota/google/callback
   ```

   In Istota, Admin > Connections shows it as "Callback URL" on the Google Workspace card. An install on your own computer answers at `127.0.0.1` and at `localhost`, so it shows two rows called "Local callback URL", and a "Public callback URL" when it has a [public address](../operate/reach-a-local-install-from-outside.md). Add all of them. Google returns to the address you started from, and refuses one that is not on its list.
7. Copy the client ID and the client secret. Keep the secret private. Anyone who has both can present themselves as your app.

**An External app in Testing loses each connection after seven days**, and everybody has to connect again. For lasting use, publish the app. Google may then [ask for verification](https://developers.google.com/identity/protocols/oauth2/production-readiness/sensitive-scope-verification), depending on the scopes and the audience.

## Enter it in Istota

1. Open Admin > Connections. On the Google Workspace card, choose Configure.
2. Set `google_workspace.enabled` to true, and enter the client ID as `google_workspace.client_id`.
3. Enter the client secret in the field `istota_google_workspace_client_secret`, not in the raw file.
4. To offer other access than the default, change `google_workspace.scopes`. This list offers Drive with writing and the calendar without:

   ```toml
   scopes = [
       "https://www.googleapis.com/auth/drive",
       "https://www.googleapis.com/auth/calendar.readonly",
   ]
   ```

   The list replaces the default one. A service that is not in it is not offered.
5. Review, submit and confirm. Istota restarts, which interrupts running tasks.

If the page is read-only, make the same changes [in the file](../operate/manage-the-stack.md#change-a-setting) and store the secret as a [credential](../operate/manage-the-stack.md#replace-a-credential) with the name `istota_google_workspace_client_secret`.

## Check that it works

The card in Admin > Connections says Configured. That means only that the settings are there. **Istota does not ask Google here**, so go on: [connect your own account](connect-your-google-account.md), and ask the bot for something in it.

| What happens | What to do |
|---|---|
| The card says Setup incomplete | It names what is missing. The hostname is set as `[site] hostname` in `config.toml` |
| Google says `redirect_uri_mismatch` | The redirect URI at Google differs from the Callback URL on the card, or the one for the address you are at is missing. Compare them letter by letter |
| Google says that the app is blocked, or the user has no access | Add the person under Test users, check the audience, or ask the Workspace's administrator to allow the app |
| Google sends the user back, and Istota shows an error, or Google says `invalid_client` | The client ID and the secret are of different clients, or the secret is old |
| The connection works, but one service does not | Enable that service's API in the project |
| Everyone has to connect again after a week | The app is still in Testing |

## Change it later

- **To take access away from everyone**, remove the scope from the list. It holds for connections that exist already: from the next time a task needs Google, it gets a token without that scope. If Google does not issue such a token, the user has to connect again. The card lists the users who had given more.
- **To offer more**, enable the API first, then add the scope. Nobody's access grows by itself. Each user has to choose the new level and connect again.
- **To replace the secret**, make a second one for the same client at Google, enter it in Istota, check, and then delete the old one. Connections stay.
- **Another client ID** ends all connections. Everybody has to connect again.
- **To turn it off**, set `google_workspace.enabled` to false. Istota then asks Google for nothing, but keeps the stored connections. To end them for good, delete the client at Google.

## Related

- [How to connect your Google account](connect-your-google-account.md)
- [Google Workspace](../../reference/google-workspace.md)
- [How to change the configuration from the web](../operate/change-configuration-from-the-web.md)
