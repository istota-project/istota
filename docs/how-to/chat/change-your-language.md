---
sidebar_label: Change your language
---

# How to change your language

This guide shows you how to have Istota's fixed messages in your language, such as the notice that holds a mail for your approval.

The bot answers in the language you write in. This setting has nothing to do with that. The web app itself stays in English after you sign in.

1. Open Settings. It starts on the Account section.
2. In the Identity card, choose your language under Language.
3. Press Save at the top.

If there is no Language field, the operator has turned translation off. If your language is not in the list, ask the operator to [offer it](../operate/review-translations.md#offer-a-language).

The first person who chooses a language starts its translation, and that takes a while. Until a message is translated and checked, it arrives in English. Commands such as `!confirm` stay as they are in every language, so type them as shown.

An operator can set it for you: `istota user ensure --name alice --language pl`.

## Check that it worked

The field still shows your language after you open Settings again. The next mail that is held for your approval has its notice in that language, in your private Talk or WhatsApp chat. Notices under the bell and on your phone stay English.

The language of the pictures and scans you send is another setting, [Document languages](../../reference/languages.md#document-languages), in the same card.

## Related

- [Languages](../../reference/languages.md)
- [How to review translations](../operate/review-translations.md)
