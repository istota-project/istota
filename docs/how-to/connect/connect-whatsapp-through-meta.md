---
sidebar_label: Connect WhatsApp through Meta
---

# How to connect WhatsApp through Meta

This guide shows you how to let people write to the bot on WhatsApp through Meta's Cloud API, the interface WhatsApp offers for business accounts. It is for the operator, who needs a shell on the machine and a Meta developer account.

To link a phone's WhatsApp instead, without a Meta account, see [how to connect WhatsApp by pairing](connect-whatsapp-by-pairing.md). An install uses one of the two.

## Before you start

- **Istota needs a public web address with a valid certificate**, since Meta calls it. An install that answers only at `localhost` has to be [given one](../operate/reach-a-local-install-from-outside.md) first.
- **Meta decides what a message costs, and changes it.** Read [its prices](https://whatsappbusiness.com/products/platform-pricing/) first. Istota starts in a mode that sends no templates, caps its attempts each month and stops at the first message Meta reports as billable. That does not guarantee a bill of zero: the stop comes after the message that revealed the charge, and the cap does not see what other apps send from the same number.
- **The bot can write freely only for a while after somebody wrote to it.** Istota counts just under 24 hours. Afterwards a scheduled message does not go out, unless you [set up a template](#reach-people-after-24-hours).
- Use a number that is for Istota alone.
- WhatsApp groups and pictures from the bot do not work this way.

## Prepare the account at Meta

Meta changes the names in its portal. Its own [collection of Cloud API pages](https://www.postman.com/meta/whatsapp-business-platform/documentation/wlk6lh4/whatsapp-cloud-api) has the current ones.

1. In Meta's developer portal, create a Business app and add the WhatsApp product. This creates or connects a WhatsApp Business Account.
2. Register the bot's number and complete what Meta asks of your account. For a first try, use the test number that Meta offers, and allow your own number as a recipient.
3. Create a system user, give it the app and the WhatsApp Business Account, and make a long-lived token with the permission `whatsapp_business_messaging`. Istota needs no other. Do not grant `business_management`.
4. Write down four values: the id of the WhatsApp Business Account, the phone number's id (not the number itself), the token, and the app's secret.
5. Make up a verify token, a random word that you will enter on both sides:

   ```bash
   openssl rand -hex 32
   ```

## Set it up in Istota

1. Put the three secrets in a private file, `credentials.json`:

   ```json
   {
     "secrets": {
       "istota_whatsapp_access_token": "the token",
       "istota_whatsapp_app_secret": "the app's secret",
       "istota_whatsapp_verify_token": "the word you made up"
     }
   }
   ```

2. Store them and delete the file. `put-files` exits 2 when it changed something, which is a success:

   ```bash
   sudo istota-stack put-files < credentials.json
   rm credentials.json
   ```

3. Add this to `/srv/app/istota/config/config.toml`. If the file has a `[whatsapp]` table already, change it there:

   ```toml
   [whatsapp]
   enabled = true
   provider = "whatsapp_cloud"
   business_phone_number = "+15551234567"

   [whatsapp.cloud]
   waba_id = "100000000000001"
   phone_number_id = "100000000000002"
   business_timezone = "America/Los_Angeles"
   ```

   `business_timezone` decides when a new month of the cap begins. Leave out `whatsapp-baileys` in `COMPOSE_PROFILES`: this way needs no extra container.

4. Restart, which interrupts running tasks, and check:

   ```bash
   sudo istota-stack down && sudo istota-stack up
   sudo istota doctor --only whatsapp.
   ```

   `whatsapp.common` names what is missing or malformed. If a value is malformed, the daemon does not start, and its log says why.

## Point Meta at Istota

1. In the app's WhatsApp configuration, enter the callback address and your verify token, and save. Meta calls the address at once, so the step before has to be done:

   ```text
   https://istota.example.com/webhooks/whatsapp
   ```

2. Subscribe to the `messages` field, and subscribe the app to the WhatsApp Business Account.

If saving fails, look at `sudo istota-stack compose logs --tail 50 web`:

| Meta gets | Meaning |
|---|---|
| 404 | WhatsApp is off, or `provider` is not `whatsapp_cloud` |
| 403 | The verify token differs, or, for a message, the app secret or an id does |
| 503 | The verify token or the app secret is not set |

**If a proxy of your own stands in front of the stack**, two things matter for this path. Its access log must not record the query string, because Meta sends the verify token in it. And it must pass the body on unchanged, since Meta signs the exact bytes. The stack's own nginx does both.

## Link your users' numbers

The bot answers only people whose number belongs to a user. **A number is a credential here:** whoever holds it can give the bot work as that user and answer its questions.

1. Open Admin > Users, choose the user, then Edit settings.
2. Under Phone, enter the WhatsApp number with `+` and the country code, and save.
3. Have them write to the bot's number. The field then says "Enrolled · Cloud API".

A person whose number WhatsApp does not show can be linked by WhatsApp's own id for them: `sudo istota user ensure --name alice --whatsapp-bsuid ID`.

## Choose what may cost money

`billing_policy` under `[whatsapp.cloud]` decides:

| Value | What Istota does |
|---|---|
| `"free_guard"` (the default) | Sends no templates. Makes at most `monthly_service_attempt_limit` attempts a month (900). Stops all sending once Meta reports a message as billable |
| `"allow_paid"` | Sends whether or not it costs money. `monthly_service_attempt_limit` still caps ordinary messages, and `0` lifts it. **Nothing in Istota caps templates.** Set a limit at Meta |

When sending has stopped, the admins and the user who got the message have an alert. **That message may already have been charged.**

1. See which message it was:

   ```bash
   sudo istota whatsapp billing-status
   ```

2. Look at the billing page at Meta, and find out why it cost money.
3. Allow sending again. This deletes the record of the message:

   ```bash
   sudo istota whatsapp billing-unblock
   ```

   The next billable message stops it again.

## Reach people after 24 hours

With `allow_paid`, one approved template can carry an answer after the window has closed.

1. At Meta, create a utility template whose text has exactly one parameter, and have it approved in the language you want. Istota puts the answer in the parameter, as one line of at most 900 characters.
2. Add it to `config.toml` and restart:

   ```toml
   [whatsapp.cloud.proactive_template]
   enabled = true
   name = "istota_answer"
   language = "en_US"
   ```

   Name and language have to match the approved template exactly.

## Check that it worked

1. Write to the bot's number from a linked phone. It answers.
2. Run `sudo istota doctor --only whatsapp.`. `whatsapp.common` and `whatsapp.billing` are OK. The checks look at your settings only, and ask Meta nothing.

If no message arrives although Meta accepted the address, check the subscription to `messages`, and look for `whatsapp.inbound.rejected` in the log of `web`.

## Related

- [How to use Istota by text or WhatsApp](../chat/use-istota-by-text-or-whatsapp.md), for your users
- [WhatsApp](../../reference/messaging/whatsapp.md)
- [`[whatsapp.cloud]`](../../reference/configuration/messaging.md#whatsappcloud)
