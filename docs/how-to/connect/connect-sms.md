---
sidebar_label: Connect SMS
---

# How to connect SMS

This guide shows you how to let people text the bot, through Twilio or Telnyx. It is for the operator, who needs a shell on the machine and an account with the provider.

## Before you start

- **Istota needs a public web address with a valid certificate**, since the provider calls it. An install that answers only at `localhost` has to be [given one](../operate/reach-a-local-install-from-outside.md) first.
- You need a phone number at the provider that can send and receive SMS. Rules for sending texts differ by country, and registering the number is between you and the provider. **Istota cannot check that.** If texts leave Istota and never arrive, look there first.
- The provider charges for texts. An answer is one text of up to six parts (`max_segments`), and there is no monthly cap in Istota. Set a limit at the provider.
- **A text is weak proof of who sent it.** A sender can be forged, and a SIM card can be swapped or copied. So a text [reaches much less](../../reference/messaging/sms.md#what-a-text-can-reach) than a message elsewhere.

## Set up the provider

Do the part for yours.

### Twilio

1. Create a Messaging Service and add your number to its senders. Istota refuses messages that do not come through that service.
2. Set the service's address for incoming messages:

   ```text
   https://istota.example.com/webhooks/sms/twilio
   ```

3. Turn on Advanced Opt-Out, and write its answers to START, STOP and HELP. Istota sends none of its own.
4. Create a restricted API key that may send messages. Note the key's SID and secret, the account's SID and Auth Token, and the Messaging Service's SID.

Twilio describes the settings in its [guide to incoming messages](https://www.twilio.com/docs/messaging/guides/webhook-request).

### Telnyx

1. Create a Messaging Profile and assign your number to it. Istota refuses messages that do not name that profile.
2. Set the profile's webhook URL:

   ```text
   https://istota.example.com/webhooks/sms/telnyx
   ```

3. In the profile, set the answers for opting in and out. Istota sends none of its own.
4. Create an API key. Note it, the public key of your account, and the profile's id.

Telnyx describes the settings in its [guide to webhooks](https://developers.telnyx.com/docs/messaging/messages/receiving-webhooks).

## Set it up in Istota

1. Put the credentials in a private file, `credentials.json`. For Twilio:

   ```json
   {
     "secrets": {
       "istota_sms_twilio_auth_token": "...",
       "istota_sms_twilio_api_key_sid": "SK...",
       "istota_sms_twilio_api_key_secret": "..."
     }
   }
   ```

   For Telnyx:

   ```json
   {
     "secrets": {
       "istota_sms_telnyx_api_key": "...",
       "istota_sms_telnyx_public_key": "...",
       "istota_sms_telnyx_messaging_profile_id": "..."
     }
   }
   ```

2. Store them and delete the file. `put-files` exits 2 when it changed something, which is a success:

   ```bash
   sudo istota-stack put-files < credentials.json
   rm credentials.json
   ```

3. Add the numbers to `/srv/app/istota/config/config.toml`, with `+` and the country code:

   ```toml
   [sms]
   enabled = true
   provider = "twilio"          # or "telnyx"
   service_numbers = ["+15551230000"]
   default_sender_number = "+15551230000"
   ```

   For Twilio, add the two values that are not secret:

   ```toml
   [sms.twilio]
   account_sid = "AC..."
   messaging_service_sid = "MG..."
   ```

4. Restart, which interrupts running tasks, and check:

   ```bash
   sudo istota-stack down && sudo istota-stack up
   sudo istota doctor --only sms.
   ```

   `sms.common` and your provider's line are OK. The checks look at your settings only, and ask the provider nothing. If a number is malformed, the daemon does not start, and its log says why.

## Link your users' numbers

The bot answers only people whose number belongs to a user. A text from any other number is ignored, and nothing of it is kept.

**Whoever holds the number can write to the bot as that user**, and reads the answers.

1. Open Admin > Users, choose the user, then Edit settings.
2. Under Phone, enter the SMS number with `+` and the country code, and save. Two users cannot have the same number.

In a terminal it is `sudo istota user ensure --name alice --sms-number +15551234567`, and `--clear-sms-number` to take it away. Clear a number at once when it is lost or changes hands.

What a text may use beyond the basics, each user chooses in Settings > Preferences, under Text messages.

## Check that it worked

1. Text the bot's number from a linked phone. It answers.
2. In web chat, that user now has a room named SMS with both messages.

If nothing arrives, look at the log for the reason:

```bash
sudo istota-stack compose logs --tail 200 web | grep sms.inbound.rejected
```

| Reason | What to do |
|---|---|
| No line at all | The provider did not reach Istota, or got a 404 because `[sms]` is off. Look at the provider's log of calls |
| `invalid signature` | The Auth Token or public key is wrong. For Twilio also when the address at Twilio is not exactly the one above, with `[site] hostname` or, where it is set, `public_hostname` |
| `unexpected account`, `unexpected messaging service`, `unexpected messaging profile` | An id in the settings differs from the provider's |
| `unexpected receiving number` | The number is not in `service_numbers` |
| `unknown_sender` | The sender's number belongs to no user |

If the message arrives and no answer does, see the text's [state](../../reference/messaging/sms.md#delivery-states) in the alert under the bell.

## Change to the other provider

Users' numbers, rooms and opt-outs stay as they are.

1. Set the account up at the new provider as above, store its credentials and add its settings. **Leave `provider` as it is**, since Istota ignores texts that come in through a provider that is not chosen. Keep the old one's settings and credentials too.
2. Move the bot's number to the new provider.
3. Change `provider` right after that, and `service_numbers` if the number is another one. Restart.
4. When no text of the old provider is on its way any more, remove its settings. Until then they let its last delivery reports in. It takes no new messages.

## Related

- [How to use Istota by text or WhatsApp](../chat/use-istota-by-text-or-whatsapp.md), for your users
- [SMS](../../reference/messaging/sms.md)
- [`[sms]`](../../reference/configuration/messaging.md#sms)
