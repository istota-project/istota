---
sidebar_label: Let Istota buy things
---

# How to let Istota buy things

This guide shows you how to let the bot pay in a web shop with a card of yours, how to answer it when it asks, and how to stop a purchase. It is for everyone with an account. You need no terminal.

**This spends real money. The limits you set in Istota decide whether it fills in your card. They do not limit what a shop charges.** Once a payment is sent, only the shop or your bank can take it back.

## Choose a card

Use a card that is made for this: a separate card, a prepaid one, or a virtual one from your bank, with a spending limit set at the bank. That limit is the only one that also holds against the shop.

Do not use your main card. The shop's page receives the number and the security code, as it does when you type them, and the page can do with them what it likes.

## Add the card

1. Open Settings > Wallet. On a phone, open Settings and then Wallet.

   If a notice there says that vaults are disabled, you cannot add a card, and your operator has to [change the install](../../reference/wallet.md#requirements) first.

2. Under Cards, choose Add card. Enter a label, such as `Shopping`, and the card's number, CVC, expiry date and cardholder name. Fill in the billing address if shops ask for one.

The number and the security code are stored encrypted, and the page never shows them again. The bot sees the label, the last four digits, the expiry date, your name and the address.

## Leave every purchase to your approval

You are done here if you want to approve each purchase. The bot fills in none of these cards without your yes until you change the spending policy.

**This holds for the cards you add here, and not for a shop where the bot is signed in and that has a card, credit or an invoice address of yours.** There it can order without filling in a card, and then no approval, limit or budget applies. Before you let it sign in at a shop, remove saved cards there.

You may still want a ceiling. Under Spending policy, choose the currency you pay in, since it is USD to begin with. Then enter a "Ceiling per purchase" and choose Save at the top of the page. The bot is then refused a purchase above it **in the policy's currency**. A purchase in another currency is not measured against the ceiling, and always waits for you.

## Let small purchases through

1. Under Spending policy, choose the currency.
2. Set "Auto limit per purchase", the largest amount that needs no approval.
3. Set "30-day auto budget", the most that may go through this way in 30 days. Both have to be above zero.
4. Leave "Scheduled tasks may spend automatically" off, unless a job of yours should buy without you.
5. Choose Save at the top of the page.

The bell tells you about each purchase that went through this way. Some purchases wait for you even below the limit, [among them](../../reference/wallet.md#what-needs-your-approval) every one from a room with other people.

The budget counts each purchase once, at the amount that the bot declared. The bot may fill in the card up to 3 times for one purchase, and **each time can lead to a charge**. Once the card was filled in, the purchase counts for 30 days, also when it ends as failed or cancelled, because the shop may have charged you. If it did not, [release it](#check-what-was-bought).

## Buy something

Ask in a private chat, and name the shop, the item and what it may cost:

```
Buy the replacement filter from shop.example with my Shopping card. No more than 25 dollars with shipping.
```

By SMS the bot cannot buy. In a room with other people, the question for approval comes to your own private room.

## Answer the question

A purchase that waits shows the shop's address, the amount with its currency, the card's label and last four digits, and what is bought.

1. **Compare the shop's address and the amount.** The description is the bot's own words. The address and the amount are what you approve.
2. Press Confirm to approve, or Cancel to decline. In a chat without buttons, answer `!confirm` or `!confirm no`. In the bell, Open takes you to the question, and Discard declines it. If you have no private chat with the bot, the bell shows the whole question with Confirm.

Your yes counts for this purchase only: this shop, this amount and this card, for the task that asked. It is good for 30 minutes and 3 attempts to fill in the card, unless your operator set other numbers, and the question names both. Each attempt can lead to a charge. If you do not answer, it lapses.

**The bot is told to compare the total at the checkout with the amount you approved, and to stop if they differ. That is an instruction to the bot, not a lock.** Check what you were charged.

## Check what was bought

Settings > Wallet lists your last 50 purchases. The amounts and results there are what the bot reported, not what the bank booked. Compare them with the shop's confirmation and your card statement.

If the bot is not sure whether an order went through, or the list says "unreported", look in the shop's account and at your bank first. **Do not ask it to try again before you know.** A page that timed out can have taken the money.

A failed, cancelled or unreported purchase that went through without your approval still counts toward the 30-day budget. When your bank confirms that nothing was charged, choose Release beside it.

## Stop a purchase

Do these in order. The first is the fastest.

1. Stop the task: press Stop in web chat, or send `!stop` in the chat it runs in.
2. In Settings > Wallet, under Purchases, choose Cancel on the purchase. Stopping the task alone leaves the approval open until its time runs out.
3. To be sure that the card is not used again, choose Pause in the card's menu.

**This stops Istota from filling in the card again. It does not stop an order that was sent, and it does not bring money back.** A card that was already filled in on a page can still be sent if the task was not stopped. For that:

- Ask the shop to cancel the order or refund it.
- If the shop does not answer, or you do not know the charge, ask your bank to block the card and dispute the payment.

## Remove the card

Choose Remove in the card's menu. Istota deletes the number and the security code and cancels the card's open purchases. This cannot be undone, and to use the card again you enter it again. The list keeps the past purchases with the label and the last four digits.

Two things stay:

- Backups that your operator made before still hold the encrypted number, for as long as they are kept.
- **A shop that saved the card can still charge it.** Remove the card there too, or have the bank block it.

## Related

- [Wallet](../../reference/wallet.md)
- [How to steer, stop or retry a task](../chat/steer-stop-or-retry-a-task.md)
