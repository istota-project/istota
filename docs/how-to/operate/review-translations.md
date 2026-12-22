---
sidebar_label: Review translations
---

# How to review translations

This guide shows you how to offer languages, and how to read, correct or refuse the translations that a model made of Istota's fixed messages. You need to be an admin.

Read at least the safety strings with somebody who speaks the language. They say what happened to a mail, or what an answer will do, and people act on them.

## Offer a language

In Admin > Configuration, or in `config.toml`, add its tag to `languages` under [`[i18n]`](../../reference/configuration/core.md#i18n), such as `da` or `pt-BR`, and restart. A tag that cannot be read stops Istota from starting, so check the spelling. Nothing is translated until somebody chooses the language.

If you take a language out, its users get English. Their choice is kept, in case you offer it again.

## Read the translations

1. Open Admin > Languages. A language is there once a user has chosen it.
2. Choose the language, and "Safety strings" in the list beside it.
3. Compare each translation with its English.

"Not reviewed" shows what nobody has read yet, and "Using English" what has no valid translation, with the reason.

## Correct, accept or refuse one

In the menu of its row:

- **Mark reviewed** records that you read it.
- **Edit** lets you write it yourself. Keep every `{placeholder}`, every `!command` and the number of lines, and add no link. If a rule is broken, the page says which one and stores nothing. The translator does not replace your text until the English changes.
- **Reject** sets it aside. Users get the English text, until the English changes.
- **Translate again** deletes it, and the translator tries again within about a minute. If you had edited it, your text is gone.

When a release changes the English of a message, it is translated again, and your correction no longer applies.

## Check that it worked

Run `sudo istota doctor --only i18n`. It counts the strings of each language, and warns about those that the translator has given up on. They stay English until you edit them or press Translate again. It skips the check when translation is off or everyone uses English.

If nothing is translated at all, look at `max_strings_per_hour`: `0` stops the translator.

## Related

- [Languages](../../reference/languages.md)
- [How to change your language](../chat/change-your-language.md)
