---
sidebar_label: Wallet
---

# Wallet

Payment cards that the bot may fill in at a web shop, and the record of each purchase. Settings > Wallet holds a user's own cards, spending policy and purchases.

Istota controls whether it fills in a card. It does not control what a shop charges, and it receives nothing from the bank. A card saved in an account at a shop, and a checkout that needs no card, are outside the wallet.

## Requirements

- The [browser container](../how-to/operate/run-the-browser-container.md), of the same release as Istota.
- On an install with more than one user, a working sandbox. Without one, adding cards, purchases and fills are refused, and what is there stays readable. `[security] allow_unsandboxed_multi_user_vaults = true` permits it anyway. **A task of one user can then read the card data of another.**

`istota doctor --only security.wallet` has three results:

| Result | Fails or warns when |
|---|---|
| `security.wallet.isolation` | Fails when the wallet is refused. Warns when the sandbox is not confirmed, or the setting above permits the wallet without one |
| `security.wallet.cards` | Warns with the number of cards whose secrets are missing or cannot be decrypted. No label and no user is named. After a change of the master key, put the old key back or add the cards again |
| `security.wallet.browser` | Warns when the browser is off, does not answer, or cannot fill in cards |

The settings are `wallet_requests_per_task`, `wallet_fills_per_purchase` and `wallet_authorization_minutes` in [`[security]`](configuration/security.md).

## Cards

| Field | Rule |
|---|---|
| Label | 1 to 64 characters, different for each card |
| Card number | 12 to 19 digits that pass the card number check. Spaces and dashes are allowed |
| CVC | 3 or 4 digits |
| Expiry | Month and year. An expired card cannot be added, and is not used |
| Cardholder name, billing address | Up to 200 characters each. The address is optional |

| Action | Effect |
|---|---|
| Edit details | Changes everything but the number and the CVC. For those, remove the card and add it again |
| Pause | No purchase can start with the card, and no approved one can fill it in |
| Resume | Makes the card usable. Purchases whose time has run out stay closed |
| Remove | Deletes the number and the CVC, and cancels the card's open purchases. Not reversible. Purchases stay in the list |

## Who sees what

| | Number and CVC | Label, last four digits, expiry, name, address |
|---|---|---|
| Settings > Wallet | No, after they are saved | Yes, the owner only |
| The bot, through its wallet command | No | Yes |
| The text of a page that the bot gets back | Removed where they appear as plain digits. A page that splits or encodes them is not caught | Yes |
| A screenshot that the bot takes | The card fields are painted over | Yes |
| The browser container | Yes, in memory | Yes |
| An admin who watches the browser under Admin > Browsers | What the page itself shows | Yes |
| The shop, its payment provider and every script on the page | Yes | What was filled in |
| Istota's database and its backups | Encrypted with the master key | Yes |

## Spending policy

| Setting | Default | Empty or zero |
|---|---|---|
| Currency | `USD` | |
| Auto limit per purchase | 0 | 0: nothing goes through without approval |
| 30-day auto budget | 0 | 0: nothing goes through without approval |
| Ceiling per purchase | empty | Empty: no ceiling. 0: every amount in the policy's currency is refused |
| Scheduled tasks may spend automatically | off | |

A user who has never saved a policy has these defaults, so every purchase waits.

## What needs your approval

A purchase goes through without approval only when all of this holds:

- it is in the policy's currency, and no automatic purchase of the last 30 days was in another
- the amount is within the auto limit, and fits in the budget together with the automatic purchases of the last 30 days
- it does not come from a scheduled task or one that such a task started, unless the policy allows that
- the room has never been shared with others
- the card's fields are on the shop's own address, or in a payment frame of Stripe, Braintree or Adyen

The budget counts a purchase once, at the declared amount and however often the card was filled in, from the day it was asked for. **Once the card was filled in, the purchase counts for its 30 days, whatever is reported about it**, also after it was cancelled or the card was removed. One that failed, was cancelled or lapsed before that does not count. There is no conversion between currencies, and changing the policy's currency does not start the budget again.

The owner of the task approves. A member's request in a [shared room](shared-rooms.md) is put to that member in a private room of their own. If there is none, it is in the bell.

## What an approval covers

| Bound to | |
|---|---|
| The shop | One exact HTTPS host, and the payment frames the question names. No subdomains |
| Amount and currency | As declared. Not checked against the page by Istota. The bot is told to compare them before it sends the order |
| Card | One |
| Task and user | The task that asked. No other task can use it |
| Time | From the approval, `wallet_authorization_minutes` (30) |
| Fills | `wallet_fills_per_purchase` (3). An attempt counts even when the browser then refuses it. **Each one can lead to a charge** |

The question shows the time and the number. A later change of the settings can shorten them for a question that is out, never extend them. A question nobody answers lapses after [`confirmation_timeout_minutes`](configuration/scheduler.md) (120).

A card is filled only into a field whose page or frame is on one of the approved hosts, over HTTPS. When a fill is refused, the rest of that step is dropped, a click on the order button included.

## What is refused

| Reason | Meaning |
|---|---|
| `weak_surface` | Asked by SMS |
| `card_not_found`, `card_paused`, `card_expired` | The card |
| `wallet_request_limit` | The task has asked `wallet_requests_per_task` times (3), refused requests included |
| `over_ceiling` | More than the ceiling, in the policy's currency |
| `request_key_conflict` | The same request again with other details |
| `purchase_not_authorized` | A fill without an open approval, or with a card that was paused, removed or has expired since |
| `purchase_expired`, `purchase_fill_limit` | A fill too late, or once too often |
| `purchase_not_found` | A purchase of another task or user |
| `purchase_not_releasable` | Release on the page, for a purchase that does not count toward the budget, or that is not `failed`, `cancelled` or `unreported` |
| `wallet_unavailable` | Asked by a guest, by mail from somebody else, or by a task nobody asked for in a shared room. Or the install has several users and no working sandbox. Or the card's secrets cannot be read |

## States of a purchase

| State | Meaning |
|---|---|
| `held` | Waits for approval |
| `authorized` | Approved, the card not filled in yet |
| `filled` | The card was filled in at least once. **The shop may have charged it** |
| `completed` | The bot reported that the order went through |
| `failed` | The bot reported that it did not |
| `cancelled` | Closed by the user or the bot |
| `declined` | The user said no |
| `expired` | Not answered, or not used in time |
| `unreported` | Filled in, and no result within an hour after the time ran out. **Check with the shop** |
| `refused` | Never allowed |

`completed` and `failed` are reports. Neither failing, cancelling nor removing a card reverses a charge. A purchase can be cancelled while it is `held`, `authorized` or `filled`.

Release, on Settings > Wallet, takes a purchase out of the 30-day budget. It is offered for an automatic one that is `failed`, `cancelled` or `unreported` and still counts. Only the user can choose it, on that page. The bot cannot.

The page lists the last 50, and older ones that can be released. The records outlive the task. Nothing is written to [Money](../features/money.md).

## The skill

```bash
istota-skill wallet cards
istota-skill wallet request --card LABEL --merchant https://shop.example --amount 24.99 --currency USD --description TEXT [--frame-host HOST] [--request-key KEY]
istota-skill wallet status ID
istota-skill wallet complete ID [--order-ref REF] [--amount 24.99]
istota-skill wallet fail ID [--reason TEXT]
istota-skill wallet cancel ID
istota-skill browse interact SESSION --purchase ID --fill-card 'number=#card' --fill-card 'cvc=#cvc'
```

The bot runs these itself. `cards` also gives what is left of the auto budget. The fields of `--fill-card` are `number`, `cvc`, `exp`, `exp_month`, `exp_year` and `name`. A field inside a payment frame is `FIELD=FRAME>>>SELECTOR`. `--request-key` makes a repeated request the same purchase.

Amounts have as many decimals as their currency, as Istota counts them: two for most, none for some such as `JPY` and `HUF`, three for some such as `KWD`.

## Used by

- [How to let Istota buy things](../how-to/connect/let-istota-buy-things.md)
