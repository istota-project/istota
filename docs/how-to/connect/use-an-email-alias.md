---
sidebar_label: Use an email alias
---

# How to use an email alias

This guide shows you how to give a shop, a site or a newsletter a mail address of its own, read what comes there, and turn it off. It is for everyone with an account.

An alias is a random address, such as `k7m2q9x4t8wd@bot.example.com`. It does not say who you are or what it is for. If one is sold or lost, you turn that one off, and no other address changes.

For newsletters you want to read in your feeds, [make an address in the feed settings](../records/follow-feeds.md#give-newsletters-an-address-of-their-own). It is an alias too, and its mail becomes posts.

You need an install with [a domain of its own](set-up-the-bot-mailbox.md#give-the-bot-a-domain-of-its-own). If there is no Aliases card in Settings > Email, yours has none. Ask your operator.

## Know what an alias does

**Mail to an alias you made never starts any work, whoever wrote it.** It is stored for you to read. The bot does not answer it, also when you write to it yourself. To give the bot a task by mail, write to [your address at Istota](../../reference/messaging/email.md#addresses).

**An alias shows where a mail was sent, not who wrote it.** Anyone who has the address can write there and claim to be the shop. Be as careful with links and invoices as with any other mail.

Use an alias for what you can afford to lose. For a bank, or an account you would have to recover, your own address is better: the text of stored mail is removed after two weeks, unless your operator changed that.

## Make one

On the web:

1. Open Settings > Email. On the Aliases card, choose New alias.
2. Under "What is it for?", enter a name for yourself, such as "Corner shop".
3. Leave "Tell me when mail arrives" on. **If you turn it off, the mail is counted and thrown away**, and you cannot read it later. That suits a form that insists on an address.
4. Choose Create, and copy the address.

In chat, ask the bot: "Make me an email address for the corner shop." It can make a few in one task.

When the bot opens an account somewhere for you, it makes an alias by itself and stores it as the user name. If the first mail to it comes soon after, such as a confirmation link, the bot goes on with the sign-up from it. Later mail starts nothing.

## Read its mail

You get a notification for each mail, and it opens the mail. To read it later, open Settings > Email and choose the alias. The newest mail is on top. Links show the address they really lead to.

You can also ask the bot: "What came to my corner shop address?" It then reads the mail, so ask in a private chat. Anyone in a shared room could see which shops you use.

Attachments are not stored with the mail. Above the mail stands which domains have written to the alias. One that has nothing to do with the shop can mean that the address was passed on, but many shops also send through another company.

## Answer from it

Ask the bot in a private chat: "Answer the last mail from the corner shop and say that I'll collect it on Friday." The answer leaves from the alias. It waits for your approval like [other mail](../chat/approve-or-discard-held-mail.md).

This works only if your operator allows it. If not, the bot says so and sends nothing. **On some installs the bot's own address stays visible in the source of the mail.** The Aliases card says so when that applies.

## Turn it off

1. In Settings > Email, find the alias. Choose Turn off in its menu.

New mail to it is thrown away from then on. What was stored stays readable, under "Turned off", and nobody else ever gets the address. Turn on in the same menu brings it back. Mail that came in between is lost.

An address with a Feeds mark belongs to your feeds. Its menu leads to the feed settings, where you can make another in its place.

An alias with a Credential mark belongs to an account that the bot opened. It has no Turn off. It ends when you [remove the credential](add-a-credential.md).

## Check that it works

Write to the alias from any mail account. Within about a minute the bell shows the mail.

| What happens | What to do |
|---|---|
| Nothing arrives | Check the address. Then ask your operator to run `istota email probe`: the mail server has to pass every address on to Istota |
| The list has a date under Last mail, and there is no mail to read | The alias was made without "Tell me when mail arrives". Make another. Above a limit for each hour, mail is only counted too |
| "The text of this message is no longer kept" | It is older than your operator's limit. Sender and subject remain |
| The bot says that it cannot make one | The message has the reason: the install has no aliases, you have reached the limit, or it made too many in this task |

## Related

- [Aliases, and what is stored](../../reference/messaging/email.md#aliases)
- [About trust in email](../../explanation/email-trust.md)
