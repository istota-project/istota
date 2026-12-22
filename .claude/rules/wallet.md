---
paths:
  - "src/istota/wallet/**"
  - "src/istota/skills/wallet/**"
  - "web/src/routes/settings/wallet/**"
---

# Wallet: cards and purchase authorization

`wallet/` owns manual cards, policy decisions and purchase records in the framework DB. It is available by default in settings and has no module database. `wallet/cards.py`, `policy.py`, `purchases.py`, `hosts.py` and `money.py` separate storage, admission, lifecycle, host normalization and amount units. User-facing documentation is `docs/reference/wallet.md`.

## Storage and reach

Card number and CVC use the existing encrypted secrets store under `service='wallet'`, keys `card:<id>:number` and `card:<id>:cvc`. They are absent from `CONNECTED_SERVICE_SCHEMA`, `vault_entries`, credential snapshots and public reveal requests. Keep card POST bodies hand-parsed and bounded: automatic validation responses can echo secret input. Errors never include submitted values. Metadata includes cardholder name and billing address and is visible to the owner's tasks.

`vault_isolation_refusal` gates writes, requests and fills. `policy.unavailable_reason` refuses a weak-surface (SMS) turn first, as `weak_surface` (`rooms.scopes.weak_turn_refused`, which fails closed; #1127), so the task is told why rather than `scopes_withheld`; `weak_surface` is one of `purchases._PUBLIC_REASONS`. `wallet` is on `WEAK_TURN_REFUSED_SCOPES`, so the check is the second layer behind reach. Withheld room scopes refuse Wallet; a member's own shared-room turn always holds for private approval. The GET settings route remains readable when isolation is refused; mutations return 403. Card removal deletes secrets and cancels open purchases through the same lifecycle helpers that close held approvals. Purchases outlive task retention and never write to the Money ledger.

## Policy and approval

`purchases.request` takes `BEGIN IMMEDIATE` before policy and budget reads. The order is unavailable, card validity, per-task request cap, same-currency ceiling, automatic eligibility, then held approval. Refusals count toward the request cap. `policy.budget_purchases` is the one rule for what the auto budget counts: auto purchases of the last thirty days that are `authorized`, `filled`, `completed` or `unreported`, or that were ever filled (`fill_count > 0`), less those the user released. A task reports the outcome, so a report never gives a filled purchase's amount back (#1392). `purchases.release_from_budget` sets `budget_released_at` on a `failed`, `cancelled` or `unreported` purchase; only the Wallet page's route calls it, never the skill, the proxy or a task. Mixed-currency history holds a request; never sum those units as a basis for automatic authorization or invent an exchange rate. The scheduled ancestry rule is the broker's `_task_context`, and shared history uses the canonical room's `room_was_ever_shared`.

A held purchase uses the existing `whatsapp_skill_requests` purchase kind, `_store_request`, digest confirmation, private preview routing and task park. There is no clean-turn bypass. Preview scalars are collapsed; the description is fenced as untrusted. The stored destination snapshots `authorization_minutes` and `fills_per_purchase`. Approval uses that window, and fill claims use the lower of the snapshot and the current cap. Describe the configured number of fills; do not call a multi-fill authorization single-use. Decline, expiry, cancellation and card removal close the corresponding held request. The automatic notice is a `task_alert`: private details in the bell, fixed `WALLET_AUTO_PUSH` text through `pushing_only`, delivery after commit.

`money.py` owns decimal places for integer minor units despite the historical `_cents` column names. `GET /settings/wallet` supplies `currency_precision = {default: 2, exceptions: CURRENCY_EXPONENTS}`. The web page passes explicit fraction digits to formatting and uses that map for parsing; local `Intl` defaults must never reinterpret stored amounts. The exception map was seeded from runtime currency data, including legacy codes; it is an application contract, not universal ISO validation. So a runtime's newer currency data never moves an entry on its own, since that would reinterpret stored amounts: CLDR 49 gives PKR 2 digits and the table keeps 0, and the page test names it. No conversion is performed.

## Private fill and browser boundary

The only release is `wallet_card` over the inherited private credential channel. The public skill-proxy socket rejects it before any DB lookup. `credential_shim.fetch_card` and `_credref`'s `CardSecret` carry boxed values resolved at parse time; there is no public fallback. A claim checks ownership, task, state, expiry, cap, card availability, isolation and room reach inside the write transaction. It increments `fill_count` once per release, not once per field. Browser failures after release still consume it.

Browse reuses its credential action path. `--fill-card` splits at the first `=`; `FIELD=FRAME>>>SELECTOR` explicitly enters a hosted field's iframe. Preflight requires `per_user_profiles`, `credential_origin_check` and `card_fill`. The container checks the target frame's HTTPS origin, supports expiry selects, masks number/CVC inputs and stops the remaining interaction after any card refusal. Text is scrubbed before clipping, including render and browse responses, of the number and CVC only (`CARD_SECRET_FIELDS`, one copy in the skill and one in the container, held equal by `tests/test_browser_navigation.py`): expiry and name are task-visible metadata, and the container's redaction set outlives the session, so a filled month of `12` hid every later `12` (ISSUE-956). An all-digit secret matches only where no digit flanks it, on both sides. The mask changes display only; the DOM value must remain to submit. Page scripts can read it or remove the mask, so no claim of protection from a hostile merchant or arbitrary page rendering belongs in docs or UI.

Static-card policy bounds releases, not charges. A task's total comparison and complete/fail report are not issuer evidence. Saved merchant cards bypass Wallet altogether. Issuer minting, recurring merchant cards and verified charge webhooks remain unimplemented.

## Doctor and verification

`doctor.check_wallet` is registered as deployment-scoped `security.wallet`, outside config-load checks. It returns separate isolation, cards and browser results. It uses `_deployment_sandboxing`'s three-state answer so `probe=False` never spawns, and skips the health request in that mode. Unlike the vault check, isolation runs even if no vault file exists. Its read-only card scan uses the store's cipher directly: `get_secret` would update access timestamps and log row identities. Report counts only, never card labels, user IDs, values or exception contents. If the cipher cannot be initialized, report unchecked cards rather than damaged cards: the standalone CLI does not source the daemon's env file. `/health` is management metadata and needs no user browser or admission lock.

Tests cover the wallet stores, approvals, private proxy, skills, web routes and page; `tests/test_doctor.py::TestWallet` covers readiness. Browser validation used the built image and a local test checkout, including cross-origin fields and a negative mask-removal artifact. It did not exercise an external Stripe checkout. Migration upgrade and skill-proxy smoke runs are separate deployment checks; unit tests do not replace them.
