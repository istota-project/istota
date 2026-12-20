# Languages

Most of what the assistant says is written by the model, which answers in the language you write in. Some messages are fixed text instead: the notice that holds an email for your approval, the reply after you send or discard it, the one-use pages a link opens. Those used to be English for everyone. Each user can now choose a language, and those messages are written in it.

English stays the only text anyone edits. A translator model translates each English message once per language, in the background, and a translation is used only after fixed rules have checked it. Until a message has a checked translation, it goes out in English. Nothing waits on the model.

## Choosing a language

Settings, Account, Identity card, Language, under Timezone. The list is the languages the operator offers (below), English first. Save with the page's Save button. The field is hidden when the operator has turned translation off.

Nothing guesses your language from what you write: the setting is the only input. The assistant's own replies still follow the language you write in, whatever the setting says.

An operator can set it too:

```bash
istota user ensure --name alice --language pl
```

and in an `istota apply` plan, as `language` on a user's profile. A tag is written in its usual form (`pl`, `pt-BR`, `zh-Hant`); `PL` and `pt_br` are accepted and stored as `pl` and `pt-BR`.

If the operator later stops offering a language, its users read English again. Their setting is kept, and comes back if the language is offered again.

## What is translated

- **Held email.** The notice in your private Talk room or WhatsApp chat that holds an email for approval, the link note posted where a reply does not answer it, and the list notice when several are held. Recipients, subject, link and expiry time are filled in after translation.
- **The replies to your answer.** "Discarded #7", "Sent #7", the failure replies, and "isn't waiting any more", on Talk and WhatsApp.
- **The review page** a held-email link opens: headings, labels, buttons, the reason the email was held and the expiry date. The email itself is shown as written.
- **Scheduled job approvals.** The notice in your private Talk room or WhatsApp chat that carries a link to approve a job's network requests, and the page it opens. The job's name, its text, host names and skill names are shown as written.
- **Credential and Google links.** The chat message that carries an `istota-credential request-link` or a Google connect link, its caution line, and the page the link opens, including the Google access levels. Credential names, hosts and Google product names (Drive, Gmail, Calendar) are not translated.
- **The link page's own states**: a dead, used or expired link, an error, a server that cannot be reached (see "The language in a link").

Dates are formatted for the language by code (Babel), never by the model. A time on its own stays `HH:mm`.

### What stays English

- Every `!command` and its arguments, in every language. A translation that changes one is refused, so the command you are told to type is always the one that works.
- `!drafts` listings, parked questions ("Task #N. Reply YES or NO."), and every other `!command` reply.
- Answers to a held email sent by email, and the release report there.
- Notifications in the bell, ntfy and iOS push text.
- The web app once you are signed in.
- Text from an error, where a reply quotes one.
- What the assistant's tools report back to the model, such as the reply to a credential link request.

## How translation works

The model translates the **template**, never the finished message. A held-email notice is built from a template such as `Held for your approval: email to {recipients}, "{subject}". …` and the recipients and subject are filled in afterwards. A stranger can write an email's subject, so a translator that saw finished notices could be steered by it, and its output is what you read before approving. With templates, nothing a third party wrote reaches the translator.

Every translation is checked before it is stored. It must keep every `{placeholder}` exactly as often as the English, every protected phrase and every `!command`, the same markup characters and the same number of lines; it may not add a link or an email address; and it may not be more than three times the English plus 40 characters. A translation that fails stays English.

Some strings say what happened to an email or what an answer will do. Those are marked as safety strings, and a translation of one is also translated back to English by a second call, and a third, cheaper model judges whether the two English texts say the same thing. Only a `same` answer is stored.

The translator runs in the scheduler about once a minute. A language is translated once some user chooses it, a batch of strings per call. A string whose translation fails is tried again after 1 hour, then 6 hours, and is then left in English until its English changes or an admin acts on it. When a release changes a string's English, every language translates it again, and the old translation is not used meanwhile. The spend is recorded as usage with the origin `i18n`, against the first user (by id) who chose that language.

## The language in a link

A held-email, credential or Google link page knows the link's user, and uses their language setting as it is when the page is opened. Before the page knows that, it can only show its own states (a dead link, an error) in the language the link names. A link sent to a user whose language is not English carries `&lang=<tag>` for that. An English user's link is unchanged.

The hint only fills that gap. Once the link's user is known, their current setting is used, whatever the link says. A hint the operator does not offer, or one that does not parse, is ignored, and the page answers as it would without one. A page that cannot reach the server stays English, since it has no translated text to show.

The hint reveals little, but not nothing. The catalog is translated only into languages some user has chosen, so a guessed link with a hint answers in that language only if someone on the server has chosen it at some point; otherwise it answers in English. On a single-user server that tells a stranger the user's language. It never reveals which user, and a known link always answers in its user's current setting.

## Reviewing translations

Admin, Languages lists the languages users have chosen, with how many users and how far each is translated. Pick a language to see every string: its English, the translation or the reason English is used, whether it is a safety string, and who reviewed it and when. Filter by text, or show only the strings using English, the ones not yet reviewed, or the safety strings.

Each string's menu has:

- **Edit**: write the translation yourself. It is checked by the same rules as the translator's, and a refusal is shown under the field with the rule it broke. Your text counts as reviewed by you, and the translator does not replace it until the English changes.
- **Mark reviewed**: record that you read the translation.
- **Reject**: set the translation aside, so the string reads as English. The translator leaves it alone until the English changes.
- **Translate again**: delete the translation, so the translator tries again within a minute.

Only admins can see the page. Reviewing safety strings with a speaker of the language is worth doing, since those are the messages a user acts on.

## Configuration

```toml
[i18n]
enabled = true
# Languages a user may choose. "en" is always offered.
languages = ["en", "cs", "de", "es", "fr", "it", "nl", "pl", "pt", "sv", "uk"]
model = "general"          # translates the catalog; a role alias or model ref
check_model = "classifier" # judges the back-translation of safety strings
timeout_seconds = 120
batch_size = 20            # strings per call, 1 to 50
max_strings_per_hour = 500 # 0 stops new translation
```

A language Babel cannot parse fails the config load, naming the entry's position. With `enabled = false`, everyone reads English, the Settings field is hidden, the translator does not run, and Admin, Languages says translation is off. Stored translations are kept.

## Checking

`istota doctor` runs `i18n.catalog`, which counts each chosen language's strings: translated, rejected, failed and not yet tried. It warns only for strings the translator has given up on, which go out in English until an admin acts on them, and names Admin, Languages as the place to do that. It skips when translation is off or every user reads English.
