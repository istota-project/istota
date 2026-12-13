<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    Alert,
    Badge,
    Button,
    Card,
    ConfirmDialog,
    Field,
    Input,
    LoadState,
    Select,
  } from '@minot/ui';
  import { notifyError, notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
  import {
    ApiError,
    applyMonarchSwitch,
    createImportAccount,
    getCategories,
    getLedgerSettings,
    getMonarchIntake,
    getTags,
    getTransactionRules,
    planMonarchSwitch,
    updateImportAccount,
    updateTransactionRule,
    type Category,
    type LedgerSettingsRow,
    type MonarchIntakeState,
    type RuleAction,
    type SwitchAccountProposal,
    type SwitchInput,
    type SwitchPlan,
    type SwitchProblem,
    type SwitchRoute,
    type Tag,
    type TransactionRule,
  } from '$lib/money/api';
  import { fieldError } from '$lib/money/categories';
  import { describeRule } from '$lib/money/rules';
  import { switchProblemHelp } from '$lib/money/switchProblems';
  import RuleSentence from './RuleSentence.svelte';

  /**
   * Moving the Monarch sync from the legacy profiles to the transaction
   * store, as four steps on one page: convert the categories, map the
   * accounts, scope the rules that name no ledger, switch.
   *
   * The page asks the server for a dry run on arrival and after every save,
   * so each step's state is the server's own check, never a guess here. The
   * dry run reads Monarch, which is why it can take a few seconds. The switch
   * is one way; nothing here goes back.
   */

  const NOTICE = { key: 'money:monarch-intake' };
  /** The problems a step of its own handles; the rest are shown at the switch. */
  const STEP_PROBLEMS = new Set(['conversion', 'accounts', 'ledgerless_rules']);

  let intake = $state<MonarchIntakeState | null>(null);
  let ledgers: LedgerSettingsRow[] = $state([]);
  let loaded = $state(false);
  let loadError = $state('');

  const activeLedgers = $derived(ledgers.filter((l) => l.archived_at === null));
  const ledgerNames = $derived(activeLedgers.map((l) => l.name.toLowerCase()));

  async function load() {
    try {
      const [current, settings] = await Promise.all([getMonarchIntake(), getLedgerSettings()]);
      intake = current;
      ledgers = settings.ledgers;
      const takesAll = settings.ledgers.filter((l) => l.archived_at === null && l.takes === 'all');
      if (!household && takesAll.length === 1) household = takesAll[0].name.toLowerCase();
      loadError = '';
    } catch (e) {
      loadError = e instanceof Error ? e.message : 'Failed to load the Monarch sync';
    } finally {
      loaded = true;
    }
    if (intake && intake.intake_mode !== 'store') await check();
  }

  onMount(load);

  function localToday(): string {
    const now = new Date();
    const pad = (n: number) => String(n).padStart(2, '0');
    return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
  }

  /** The server writes its messages lowercase-first, to be joined; shown alone, they start a sentence. */
  function sentence(message: string): string {
    return message.charAt(0).toUpperCase() + message.slice(1);
  }

  // ----- the check (a dry run) -----

  let cutover = $state(localToday());
  let household = $state('');
  let checking = $state(false);
  let plan = $state<SwitchPlan | null>(null);
  let checkError = $state('');
  let cutoverError = $state('');

  function input(): SwitchInput {
    const out: SwitchInput = { cutover };
    if (household) out.household = household;
    return out;
  }

  async function check() {
    checking = true;
    checkError = '';
    cutoverError = '';
    try {
      plan = await planMonarchSwitch(input());
      if (!household && plan.household) household = plan.household;
      resetAccountDrafts(plan.accounts);
      await loadLedgerlessRules(problemFor('ledgerless_rules')?.rule_ids ?? []);
    } catch (e) {
      const refusal = fieldError(e);
      if (refusal?.field === 'cutover') cutoverError = sentence(refusal.message);
      else checkError = e instanceof Error ? e.message : 'The check failed';
    } finally {
      checking = false;
    }
  }

  function problemFor(precondition: string): SwitchProblem | undefined {
    return plan?.problems.find((p) => p.precondition === precondition);
  }

  const otherProblems = $derived(
    (plan?.problems ?? []).filter((p) => !STEP_PROBLEMS.has(p.precondition)),
  );

  // ----- step 1: categories -----

  const categoriesDone = $derived(
    !!intake && (intake.conversion.applied || intake.conversion.convertible === 0),
  );

  // ----- step 2: accounts -----

  /** Monarch accounts the check saw, which are the ones that can be mapped here. */
  const mappable = $derived((plan?.accounts ?? []).filter((a) => a.seen && a.source_account));
  const unseen = $derived(
    (plan?.accounts ?? []).filter((a) => !a.seen && a.import_account_id === null),
  );
  const householdKey = $derived(plan?.household ?? household);
  /** The ledgers by name, for the text: the one taking everything and the ones taking a tag. */
  const allName = $derived(householdKey || 'the ledger that takes everything');
  const taggedList = $derived(
    (plan?.routes ?? []).filter((r) => r.takes !== 'all').map((r) => r.ledger),
  );
  const taggedName = $derived(
    taggedList.length > 0 ? taggedList.join(' and ') : 'your other ledgers',
  );
  const names = $derived({ all: allName, tagged: taggedName });
  const accountColumns = $derived.by(() => {
    const names = [...ledgerNames];
    if (householdKey && names.includes(householdKey)) {
      names.splice(names.indexOf(householdKey), 1);
      names.unshift(householdKey);
    }
    return names;
  });

  let accountDrafts: Record<string, Record<string, string>> = $state({});
  let savingAccounts = $state(false);
  let accountErrors: Record<string, string> = $state({});

  function resetAccountDrafts(accounts: SwitchAccountProposal[]) {
    const next: Record<string, Record<string, string>> = {};
    for (const account of accounts) {
      if (account.source_account) next[account.source_account] = { ...account.ledgers };
    }
    accountDrafts = next;
    accountErrors = {};
  }

  function draftValue(account: SwitchAccountProposal, ledger: string): string {
    return accountDrafts[account.source_account ?? '']?.[ledger] ?? '';
  }

  function setDraft(account: SwitchAccountProposal, ledger: string, value: string) {
    const key = account.source_account ?? '';
    accountDrafts[key] = { ...(accountDrafts[key] ?? {}), [ledger]: value };
  }

  function changed(account: SwitchAccountProposal): boolean {
    if (!account.ready) return true;
    const draft = accountDrafts[account.source_account ?? ''] ?? {};
    return accountColumns.some((l) => (draft[l] ?? '').trim() !== (account.ledgers[l] ?? ''));
  }

  const accountsToSave = $derived(mappable.filter(changed));
  const accountsReady = $derived(mappable.filter((a) => a.ready).length);

  async function saveAccounts() {
    savingAccounts = true;
    accountErrors = {};
    let saved = 0;
    for (const account of accountsToSave) {
      const key = account.source_account as string;
      const ledgerMap: Record<string, string> = {};
      for (const [ledger, value] of Object.entries(accountDrafts[key] ?? {})) {
        if (value.trim()) ledgerMap[ledger] = value.trim();
      }
      if (householdKey && !ledgerMap[householdKey]) {
        accountErrors[key] = `Fill in the ${householdKey} account.`;
        continue;
      }
      try {
        if (account.import_account_id === null) {
          await createImportAccount({
            source: 'monarch-api',
            source_account: key,
            label: account.label,
            enabled: true,
            business: false,
            ledgers: ledgerMap,
          });
        } else {
          await updateImportAccount(account.import_account_id, {
            label: account.label,
            ledgers: ledgerMap,
          });
        }
        saved += 1;
      } catch (e) {
        const refusal = fieldError(e);
        accountErrors[key] = refusal
          ? refusal.message
          : e instanceof Error
            ? e.message
            : 'Saving failed';
      }
    }
    savingAccounts = false;
    if (saved > 0) notifySuccess(`Saved ${saved} account${saved === 1 ? '' : 's'}`, NOTICE);
    const failed = { ...accountErrors };
    await check();
    // A failed row keeps its message across the check, which resets the drafts.
    accountErrors = failed;
  }

  // ----- step 3: rules with no ledger -----

  let ledgerless: TransactionRule[] = $state([]);
  let ruleCategories: Category[] = $state([]);
  let ruleTags: Tag[] = $state([]);
  let ruleLedger: Record<number, string> = $state({});
  let savingRule = $state<number | null>(null);

  async function loadLedgerlessRules(ids: number[]) {
    if (ids.length === 0) {
      ledgerless = [];
      return;
    }
    try {
      const [rules, categories, tags] = await Promise.all([
        getTransactionRules(),
        getCategories(),
        getTags(),
      ]);
      ledgerless = rules.rules.filter((r) => ids.includes(r.id));
      ruleCategories = categories.categories;
      ruleTags = tags.tags;
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to load the rules', NOTICE);
    }
  }

  const ruleLedgerOptions = $derived(activeLedgers.map((l) => ({ value: l.name, label: l.name })));

  function scoped(action: RuleAction, ledger: string): RuleAction {
    if ((action.type === 'skip' || action.type === 'book') && !action.ledger) {
      return { ...action, ledger };
    }
    return action;
  }

  async function scopeRule(rule: TransactionRule) {
    const ledger = ruleLedger[rule.id];
    if (!ledger) return;
    savingRule = rule.id;
    try {
      await updateTransactionRule(rule.id, {
        name: rule.name,
        source: rule.source,
        priority: rule.priority,
        enabled: rule.enabled,
        note: rule.note,
        hint: rule.hint,
        conditions: rule.conditions,
        actions: rule.actions.map((a) => scoped(a, ledger)),
      });
      notifySuccess(`Rule ${rule.id} now acts only in ${ledger}`, NOTICE);
    } catch (e) {
      notifyError(e instanceof Error ? e.message : `Failed to save rule ${rule.id}`, NOTICE);
      savingRule = null;
      return;
    }
    savingRule = null;
    await check();
  }

  // ----- step 4: the switch -----

  const householdOptions = $derived(
    activeLedgers.map((l) => ({ value: l.name.toLowerCase(), label: l.name })),
  );

  function routeText(route: SwitchRoute): string {
    if (route.takes === 'all') return 'every Monarch transaction';
    let text = `transactions tagged #${route.tag}`;
    if (route.books_from) text += ` from ${route.books_from} on`;
    if (route.adopts_profile) text += `, keeping what it already has`;
    return text;
  }

  let confirmOpen = $state(false);
  let applyProblems: SwitchProblem[] = $state([]);

  async function apply() {
    if (!plan) return;
    applyProblems = [];
    let result;
    try {
      result = await applyMonarchSwitch(input());
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && Array.isArray(e.payload?.problems)) {
        applyProblems = e.payload.problems;
        return false;
      }
      throw e;
    }
    if (result.status === 'partial') {
      notifyWarning(
        'Monarch now syncs into the transaction store, but booking the stored transactions again did not finish. The next sync finishes it.',
        NOTICE,
      );
    } else {
      notifySuccess('Monarch now syncs into the transaction store', NOTICE);
    }
    plan = null;
    await load();
  }
</script>

{#snippet stepStatus(done: boolean, pending: boolean = false)}
  {#if done}
    <Badge size="sm" variant="success">Done</Badge>
  {:else if !pending}
    <Badge size="sm" variant="warn">To do</Badge>
  {/if}
{/snippet}

{#snippet problemList(problems: SwitchProblem[])}
  <ul class="list-reset problem-list">
    {#each problems as problem, i (i)}
      {@const help = switchProblemHelp(problem, base, names)}
      <li class="vstack" style:--vstack-gap="var(--space-1)">
        <span>{sentence(problem.message)}</span>
        {#if help}
          <span class="caption">{help.detail}</span>
          {#if help.links.length > 0}
            <span class="hstack wrap">
              {#each help.links as link (link.href)}
                <a class="link-quiet" href={link.href}>{link.label}</a>
              {/each}
            </span>
          {/if}
        {/if}
      </li>
    {/each}
  </ul>
{/snippet}

<LoadState loading={!loaded} error={loadError} onRetry={load}>
  {#if intake?.intake_mode === 'store'}
    <Alert variant="success" title="Monarch syncs into the store">
      The switch is done. Older history comes in with
      <code>istota money monarch backfill --since YYYY-MM-DD</code>, from the command line.
    </Alert>
  {:else if intake}
    {#if checkError}
      <Alert variant="danger" title="Could not check Monarch">
        {checkError}
        {#snippet actions()}
          <Button variant="secondary" size="sm" onclick={check} loading={checking}>Try again</Button
          >
        {/snippet}
      </Alert>
    {/if}

    <Card title="1. Convert your Monarch categories">
      {#snippet status()}{@render stepStatus(categoriesDone)}{/snippet}
      {#if categoriesDone}
        <p class="step-text">
          Your Monarch category rules are categories now, each with an account per ledger.
        </p>
      {:else}
        <p class="step-text">
          Your {intake.conversion.convertible} Monarch category rules each book straight into an account
          in
          {taggedName}. Converting turns each into a category that knows its account in every
          ledger, so
          {allName} can book it too. You review the list before anything changes, and nothing your ledgers
          already hold is touched.
        </p>
        <div>
          <Button variant="primary" href="{base}/money/settings/ledgers/convert"
            >Review and convert</Button
          >
        </div>
      {/if}
    </Card>

    <Card title="2. Give each Monarch account its account in {allName}">
      {#snippet status()}{@render stepStatus(!!plan && !problemFor('accounts'), !plan)}{/snippet}
      {#if !plan}
        <p class="step-text muted">
          {checking ? 'Reading your Monarch accounts…' : 'Waiting for the check.'}
        </p>
      {:else if mappable.length === 0}
        <p class="step-text">The check saw no Monarch accounts.</p>
      {:else}
        <p class="step-text">
          The {allName} ledger books every transaction, so each Monarch account needs its own account
          there. The suggestions are filled in; change any that are wrong and save. A blank account in
          {taggedName}
          means that ledger's default.
        </p>
        <div class="table-scroll">
          <table class="table table--dense accounts-table">
            <thead>
              <tr>
                <th>Monarch account</th>
                {#each accountColumns as ledger (ledger)}
                  <th>In {ledger}</th>
                {/each}
                <th class="col-status"><span class="visually-hidden">Status</span></th>
              </tr>
            </thead>
            <tbody>
              {#each mappable as account (account.source_account)}
                {@const key = account.source_account ?? ''}
                <tr>
                  <td class="cell-wrap">
                    {account.label || key}
                    {#if accountErrors[key]}<span class="cell-error">{accountErrors[key]}</span
                      >{/if}
                  </td>
                  {#each accountColumns as ledger (ledger)}
                    <td data-label="In {ledger}">
                      <Input
                        dense
                        monospace
                        value={draftValue(account, ledger)}
                        oninput={(e) => setDraft(account, ledger, e.currentTarget.value)}
                        aria-label="{account.label} in {ledger}"
                        placeholder={ledger === householdKey ? 'Required' : 'Default'}
                        disabled={savingAccounts}
                      />
                    </td>
                  {/each}
                  <td class="col-status">
                    {#if account.ready && !changed(account)}
                      <Badge size="sm" variant="success">Saved</Badge>
                    {:else if account.suggested.length > 0 && account.import_account_id === null}
                      <Badge size="sm" variant="neutral">Suggested</Badge>
                    {:else}
                      <Badge size="sm" variant="warn">Not saved</Badge>
                    {/if}
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
        {#if unseen.length > 0}
          <p class="caption step-text">
            {unseen.length} more account{unseen.length === 1 ? '' : 's'} in your account map had no recent
            Monarch transactions: {unseen.map((a) => a.label).join(', ')}. A transaction on one
            later waits in Review until it has an account.
          </p>
        {/if}
        <div class="hstack step-actions">
          <Button
            variant={accountsToSave.length > 0 ? 'primary' : 'secondary'}
            onclick={saveAccounts}
            loading={savingAccounts}
            loadingLabel="Saving…"
            disabled={accountsToSave.length === 0 || checking}
            >{accountsToSave.length > 0
              ? `Save ${accountsToSave.length} account${accountsToSave.length === 1 ? '' : 's'}`
              : 'All saved'}</Button
          >
          <span class="caption">{accountsReady} of {mappable.length} saved</span>
        </div>
      {/if}
    </Card>

    {#if ledgerless.length > 0}
      <Card title="3. Pick a ledger for these rules">
        {#snippet status()}{@render stepStatus(false)}{/snippet}
        <p class="step-text">
          These rules name no ledger, so they act in every ledger. Once {allName} takes everything, a
          skip or an account meant for {taggedName} would reach {allName} too. Pick the ledger each belongs
          to.
        </p>
        <ul class="divided-list">
          {#each ledgerless as rule (rule.id)}
            <li class="rule-row">
              <div class="vstack rule-text" style:--vstack-gap="0">
                {#if rule.name}<span class="title-card">{rule.name}</span>{/if}
                <RuleSentence description={describeRule(rule, ruleCategories, ruleTags)} />
              </div>
              <div class="hstack">
                <Select
                  value={ruleLedger[rule.id] ?? ''}
                  onValueChange={(v: string) => (ruleLedger[rule.id] = v)}
                  options={ruleLedgerOptions}
                  placeholder="Ledger"
                  ariaLabel="Ledger for rule {rule.id}"
                />
                <Button
                  variant="secondary"
                  size="sm"
                  onclick={() => scopeRule(rule)}
                  loading={savingRule === rule.id}
                  disabled={!ruleLedger[rule.id] || savingRule !== null}>Save</Button
                >
              </div>
            </li>
          {/each}
        </ul>
      </Card>
    {/if}

    <Card title="{ledgerless.length > 0 ? 4 : 3}. Switch">
      <div class="switch-form control-row">
        <Field label="Start date" error={cutoverError} layout="compact">
          <Input
            type="date"
            bind:value={cutover}
            max={localToday()}
            invalid={!!cutoverError}
            onchange={check}
          />
        </Field>
        <Field label="Ledger that takes everything" layout="compact">
          <Select
            value={household}
            onValueChange={(v: string) => {
              household = v;
              check();
            }}
            options={householdOptions}
            placeholder="Pick a ledger"
            fullWidth
          />
        </Field>
        <Button variant="secondary" size="sm" onclick={check} loading={checking}>Check again</Button
        >
      </div>

      {#if plan}
        <div class="vstack" style:--vstack-gap="var(--space-1)">
          <span class="caption">From the start date on:</span>
          <ul class="list-reset what-happens">
            {#each plan.routes as route (route.ledger)}
              <li><strong>{route.ledger}</strong> books {routeText(route)}.</li>
            {/each}
            {#if plan.rescope.length > 0}
              <li>
                {plan.rescope.length} rule{plan.rescope.length === 1 ? '' : 's'} with no ledger
                {plan.rescope.length === 1 ? 'is' : 'are'} scoped to {plan.rescope[0].ledger}.
              </li>
            {/if}
            <li>
              The Monarch profiles stop syncing. Everything {taggedName} already holds stays exactly as
              it is.
            </li>
            <li>The first sync reads {plan.first_sync.fetched} recent transactions.</li>
          </ul>
        </div>
        {#if otherProblems.length > 0}
          <Alert appearance="inline" variant="danger" title="Not ready to switch">
            {@render problemList(otherProblems)}
          </Alert>
        {/if}
        {#if plan.notices.length > 0}
          <Alert appearance="inline" variant="info">
            <ul class="list-reset">
              {#each plan.notices as notice, i (i)}<li>{sentence(notice.message)}</li>{/each}
            </ul>
          </Alert>
        {/if}
      {/if}

      {#snippet footer()}
        <span class="caption">
          {plan?.ready ? 'Ready.' : 'Finish the steps above first.'} There is no switching back.
        </span>
        <Button
          variant="primary"
          onclick={() => {
            applyProblems = [];
            confirmOpen = true;
          }}
          disabled={!plan?.ready || checking}>Switch to the store</Button
        >
      {/snippet}
    </Card>
  {/if}
</LoadState>

<ConfirmDialog
  bind:open={confirmOpen}
  title="Switch Monarch to the store"
  confirmLabel="Switch"
  onConfirm={apply}
>
  {#snippet body()}
    {#if applyProblems.length > 0}
      <Alert appearance="inline" variant="danger" title="The switch was refused">
        {@render problemList(applyProblems)}
      </Alert>
    {:else}
      <p class="confirm-text">
        Are you sure you want to switch Monarch to the transaction store from {cutover}? The Monarch
        profiles stop syncing, and there is no switching back.
      </p>
    {/if}
  {/snippet}
</ConfirmDialog>

<style>
  .step-text,
  .confirm-text {
    margin: 0;
  }

  .step-actions {
    gap: var(--space-2);
  }

  .problem-list,
  .what-happens {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }

  .what-happens {
    gap: var(--space-1);
  }

  .switch-form {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-end;
    gap: var(--space-2);
  }

  .accounts-table .col-status {
    width: 7rem;
    text-align: right;
  }

  .accounts-table .cell-error {
    display: block;
    font-size: var(--text-xs);
    color: var(--status-danger-fg);
  }

  .rule-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .rule-text {
    min-width: 0;
  }

  /* On a phone each row stacks: its name, then each field with its column's
     name above it, full width. */
  @media (max-width: 640px) {
    .accounts-table,
    .accounts-table tbody {
      display: block;
    }

    .accounts-table thead {
      display: none;
    }

    .accounts-table tr {
      display: flex;
      flex-direction: column;
      gap: var(--space-1);
      padding-block: var(--space-2);
      border-bottom: 1px solid var(--border-subtle);
    }

    .accounts-table td {
      display: block;
      width: auto;
      padding: 0;
      border: 0;
      text-align: left;
    }

    .accounts-table .col-status {
      width: auto;
      text-align: left;
    }

    .switch-form {
      flex-direction: column;
      align-items: stretch;
    }

    .accounts-table td[data-label]::before {
      content: attr(data-label);
      display: block;
      font-size: var(--text-xs);
      color: var(--text-muted);
    }
  }
</style>
