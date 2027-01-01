---
sidebar_label: WhatsApp adapters
---

# About the two WhatsApp adapters

Istota can reach WhatsApp in two ways. One links to a phone's account like a computer does, with the Baileys library. The other uses Meta's Cloud API, the interface that WhatsApp offers for business accounts. An install has one of them, and this page is about what each costs you.

## Side by side

| | By pairing (`baileys`) | Through Meta (`whatsapp_cloud`) |
|---|---|---|
| What you need | A phone with WhatsApp | A Meta business account and a registered number |
| Offered by WhatsApp for this use | No | Yes |
| Can the number be blocked for it | Yes | Meta's rules for business accounts apply |
| Charges for messages | None that Istota knows of | Meta's prices |
| When the bot may write first | At any time | For about a day after the person wrote, later only with a paid template |
| Groups | Yes | No |
| Pictures from the bot, GIFs to it | Yes | No |
| Public web address | Not needed | Needed |
| Secret on the machine | The session, which is the whole account | A token for one app |

Pairing is the default because it works for a household or a small group on a machine at home, with no business account. It is not the default because it is safer.

## What pairing risks

A paired session looks to WhatsApp like somebody's computer. It is not meant for programs, and three things follow.

**The number can be blocked.** WhatsApp decides what looks automated, and Istota cannot know where the line is. Many messages, and many groups, make it more likely. So the number should be the bot's own, and one that you can do without. Linking your personal number would put your own chats at stake.

**It can stop overnight.** The protocol is not published and changes without notice. Then nothing gets through until the library is fixed and a release of Istota carries the fix.

**The session is the account.** The files that pairing leaves can be used from anywhere, to read and to send, and nobody is asked again. A code that is shown for pairing is worth the same for as long as it is valid. For this reason a code appears only when an admin asks for one, only for some minutes, and is not stored with the backups. And for this reason Istota does not delete an old session on its own: it might be the one that works. The price is that old sessions lie there until somebody removes them.

There is one thing that pairing again does not do. If somebody copied the session, a new pairing makes a new device beside the copy. Only removing the device on the phone ends it.

## What the Cloud API costs

This is the way WhatsApp means programs to be connected, and the limits are of another kind. Meta sets prices, and can change them. And a business may write freely only for a while after a person wrote to it. A reminder for tomorrow evening may find the door closed.

Istota starts out careful. It sends nothing that is known to cost money, counts what it tries, and stops at the first message that Meta reports as billable. That is a brake and not a guarantee. The first charge has happened by then, and messages that another program sends from the same number are not in the count.

The alternative setting accepts charges. It allows one approved template to carry an answer outside the window, and there Istota has no limit of its own.

## Why it does not send twice

A message may have gone out although the connection broke before the confirmation came. Trying again could send a private answer twice, and with Meta it could cost twice. So Istota sends each answer at most once and says "delivery unknown" when it does not know. The answer is still in the web app.

For the same reason Istota does not switch from one adapter to the other when one fails.

## Whose number it is

Istota knows a person by the account that WhatsApp names, and that differs between the two.

Through Meta, the id is WhatsApp's own, and the phone number only serves to recognise a person the first time. If the number is given up and somebody else gets it, their id is a different one.

With pairing, the id contains the phone number, so the next person who gets the number writes with the same id. Istota therefore also remembers the encryption key of the user's main phone and the WhatsApp account behind the number, and compares them with each message.

When one of these is different, on either adapter, the number is [put on hold](../reference/messaging/whatsapp.md#a-number-on-another-phone): nothing from it runs as the user until somebody confirms that it is still theirs. Istota asks rather than refuses, because a person who only changes phones looks the same from outside as a new holder.

The hold is no guarantee. With pairing, **whoever gets a number before the user's own phone has written to the bot is that user for Istota**, since there is nothing to compare with yet. So a user who gives up a number should have an admin remove it from their account first.

Neither way helps when the person's phone or account is in other hands. Whoever has it writes as that user.

## Related

- [How to connect WhatsApp by pairing](../how-to/connect/connect-whatsapp-by-pairing.md)
- [How to connect WhatsApp through Meta](../how-to/connect/connect-whatsapp-through-meta.md)
- [WhatsApp](../reference/messaging/whatsapp.md)
