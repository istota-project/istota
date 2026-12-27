---
sidebar_label: Languages
---

# Languages

A few messages of Istota are fixed text and not written by the model that answers you. A user can have them in their own language. English is the original, and a model translates it in the background.

The choice is made in Settings, in the Identity card of the Account section, or by an operator with [`istota user ensure --language`](cli/istota.md#user-management) or a [settings plan](settings-plan.md). Tags are written as `pl`, `pt-BR` or `zh-Hant`; `PL` and `pt_br` are accepted. The offered languages and the models are set under [`[i18n]`](configuration/core.md#i18n).

## What is translated

| Message | Filled in as it is |
|---|---|
| The notice that holds a mail for approval, in your private Talk or WhatsApp chat, and the list of several | Recipients, subject, link |
| The reply after you send or discard it there | Its number |
| The page to review a held mail | The mail |
| The notice and page to approve a job's network requests | The job's name and text, hosts, skills |
| The message and page to enter a credential or connect Google | Names of credentials, hosts and Google products |
| What these pages say about a used, expired or wrong link | |

Dates are written as in the language. A time stays `HH:mm`.

## What stays English

- The web app after sign-in, the bell, ntfy, and alerts on the phone
- Every `!command`, its listings and its answers
- Answers to a held mail that are given by mail
- Errors that a message quotes
- What tools report to the model

## How a translation is made

| Step | |
|---|---|
| When | About once a minute, for languages that somebody chose. Until it is done, the message goes out in English |
| What the model gets | The template with `{placeholders}`. Never a finished message, so nothing that a stranger wrote |
| Checks | The same placeholders, commands, protected words, markup and number of lines. No added link or address. At most three times the length of the English plus 40 characters |
| Safety strings | Also translated back to English, and another model judges whether both say the same. Only a clear yes is accepted |
| After a failure | Again after 1 hour and after 6 hours. Then it stays English until its English changes or an admin acts |
| When the English changes | Every language is translated again. The old translation is not used |
| Cost | Counted in [usage](usage.md) as `i18n`, for the first user, by ID, who chose the language |

## The language in a link

A link sent to somebody whose language is not English ends in `&lang=` with it. The page uses it only as long as it does not know whose link it is, for example when the link has expired. As soon as it knows, the user's present setting counts. A language that is not offered is ignored.

On a server where a language is in use, a page with a made-up link and that language answers in it. So a stranger can learn that somebody there chose it, but not who.

A page that cannot reach the server is in English.

## Document languages

The text in a picture is read by Tesseract, which has to be told the language. Each user can choose up to 3 document languages in Settings, in the Identity card, with the most common one first. This choice does not change the language of Istota's messages. An operator can set it with [`istota user ensure --document-language`](cli/istota.md#options-of-user-ensure) or a [settings plan](settings-plan.md).

A picture is read in the first of these that is there, and always in English too:

1. Languages named for one picture, as in "read this again, it is in Czech"
2. The user's document languages
3. The language the user gets Istota's messages in

This holds for pictures sent to the bot and pictures the bot reads itself. The order matters little for clean print and more for a poor scan. Each language makes reading slower.

The stack's image has every language that Debian packages for Tesseract, about 120. A language whose data is missing is left out, and the rest and English are used. Settings then shows it as not installed, and `istota doctor` names it in [`runtime.document_languages`](doctor-checks.md#runtime).

Tags are written as above. A territory is dropped, so `pt-BR` is kept as `pt`. A language with two scripts has a tag for each, such as `sr` and `sr-Latn`. The name Tesseract uses for a language is accepted as well, which is the only way to name an old form such as `spa_old`.

## Used by

- [How to change your language](../how-to/chat/change-your-language.md)
- [How to review translations](../how-to/operate/review-translations.md)
