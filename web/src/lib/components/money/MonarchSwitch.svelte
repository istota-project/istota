<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    Alert,
    Badge,
    Button,
    Card,
    Checkbox,
    ConfirmDialog,
    Field,
    FormModal,
    Input,
    LoadState,
    Select,
  } from '@minot/ui';
  import { notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
  import {
    ApiError,
    applyMonarchSwitch,
    createImportAccount,
    getLedgerSettings,
    getMonarchIntake,
    planMonarchSwitch,
    updateImportAccount,
    type LedgerSettingsRow,
    type MonarchIntakeState,
    type SwitchAccountProposal,
    type SwitchInput,
    type SwitchPlan,
    type SwitchProblem,
    type SwitchRoute,
  } from '$lib/money/api';
  import { fieldError } from '$lib/money/categories';
  import { SWITCH_ACCOUNTS_ANCHOR, switchProblemHelp } from '$lib/money/switchProblems';

  /**
   * The switch of the Monarch sync from the legacy profiles to the
   * transaction store, the body of its own settings page.
   *
   * The switch is a dry run first: the server plans it from a live Monarch
   * fetch and lists every check that failed. Each Monarch account the plan
   * finds unmapped can be mapped here, which makes the plan stale, so the
   * page asks for a new dry run. The apply sends the cutover the dry run
   * used. It is one way; nothing here goes back.
   */

  const NOTICE = { key: 'money:monarch-intake' };

  let intake = $state<MonarchIntakeState | null>(null);
  let ledgers: LedgerSettingsRow[] = $state([]);
  let loaded = $state(false);
  let loadError = $state('');

  async function load() {
    try {
      const [current, settings] = await Promise.all([getMonarchIntake(), getLedgerSettings()]);
      intake = current;
      ledgers = settings.ledgers;
      // The ledger whose route takes everything is the household, when there is one.
      const takesAll = settings.ledgers.filter((l) => l.archived_at === null && l.takes === 'all');
      if (!household && takesAll.length === 1) household = takesAll[0].name.toLowerCase();
      loadError = '';
    } catch (e) {
      loadError = e instanceof Error ? e.message : 'Failed to load the Monarch sync';
    } finally {
      loaded = true;
    }
  }

  onMount(load);

  const activeLedgers = $derived(ledgers.filter((l) => l.archived_at === null));

  function localToday(): string {
    const now = new Date();
    const pad = (n: number) => String(n).padStart(2, '0');
    return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
  }

  // ----- the dry run -----

  let cutover = $state(localToday());
  let household = $state('');
  let planning = $state(false);
  let plan = $state<SwitchPlan | null>(null);
  let stale = $state(false);
  let planError = $state('');
  let cutoverError = $state('');

  const householdOptions = $derived([
    { value: '', label: 'The ledger that takes everything' },
    ...activeLedgers.map((l) => ({ value: l.name.toLowerCase(), label: l.name })),
  ]);

  function input(): SwitchInput {
    const out: SwitchInput = { cutover };
    if (household) out.household = household;
    return out;
  }

  async function dryRun() {
    planning = true;
    planError = '';
    cutoverError = '';
    try {
      plan = await planMonarchSwitch(input());
      stale = false;
    } catch (e) {
      plan = null;
      const refusal = fieldError(e);
      if (refusal?.field === 'cutover') cutoverError = sentence(refusal.message);
      else planError = e instanceof Error ? e.message : 'The dry run failed';
    } finally {
      planning = false;
    }
  }

  /** The server writes its messages lowercase-first, to be joined; shown alone, they start a sentence. */
  function sentence(message: string): string {
    return message.charAt(0).toUpperCase() + message.slice(1);
  }

  function routeText(route: SwitchRoute): string {
    let text = route.takes === 'all' ? 'Everything' : `#${route.tag}`;
    if (route.books_from) text += ` from ${route.books_from}`;
    if (route.adopts_profile) text += `, adopting what the profile ${route.adopts_profile} booked`;
    return text;
  }

  // ----- the apply -----

  let confirmOpen = $state(false);
  let applyProblems: SwitchProblem[] = $state([]);

  async function apply() {
    if (!plan) return;
    applyProblems = [];
    const sent: SwitchInput = { cutover: plan.cutover };
    if (household) sent.household = household;
    let result;
    try {
      result = await applyMonarchSwitch(sent);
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

  // ----- mapping an account -----

  let mapping = $state<SwitchAccountProposal | null>(null);
  let mapOpen = $state(false);
  let mapForm = $state({ label: '', business: false, ledgers: {} as Record<string, string> });
  let mapErrors: Record<string, string> = $state({});

  const mapLedgers = $derived.by(() => {
    const names = activeLedgers.map((l) => l.name.toLowerCase());
    for (const name of Object.keys(mapForm.ledgers)) if (!names.includes(name)) names.push(name);
    return names;
  });

  function startMap(account: SwitchAccountProposal) {
    mapErrors = {};
    mapForm = { label: account.label, business: false, ledgers: { ...account.ledgers } };
    mapping = account;
    mapOpen = true;
  }

  async function saveMap() {
    const account = mapping;
    if (!account || !account.source_account) return;
    mapErrors = {};
    const ledgerMap: Record<string, string> = {};
    for (const [ledger, value] of Object.entries(mapForm.ledgers)) {
      if (value.trim()) ledgerMap[ledger] = value.trim();
    }
    try {
      if (account.import_account_id === null) {
        await createImportAccount({
          source: 'monarch-api',
          source_account: account.source_account,
          label: mapForm.label.trim(),
          enabled: true,
          business: mapForm.business,
          ledgers: ledgerMap,
        });
      } else {
        await updateImportAccount(account.import_account_id, {
          label: mapForm.label.trim(),
          business: mapForm.business,
          ledgers: ledgerMap,
        });
      }
    } catch (e) {
      const refusal = fieldError(e);
      if (refusal) {
        mapErrors = { [refusal.field]: refusal.message };
        return false;
      }
      throw e;
    }
    notifySuccess(`Mapped ${mapForm.label.trim() || account.label}`, NOTICE);
    mapping = null;
    stale = true;
  }
</script>

{#snippet problemList(problems: SwitchProblem[])}
  <ul class="list-reset problem-list">
    {#each problems as problem, i (i)}
      {@const help = switchProblemHelp(problem, base)}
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
    <Card
      title="Dry run"
      description="A dry run reads Monarch and checks everything the switch needs, without writing anything."
    >
      <dl class="kv switch-facts">
        <dt>Categories</dt>
        <dd>
          {#if intake.conversion.applied}
            Converted
          {:else if intake.conversion.convertible > 0}
            {intake.conversion.convertible} to convert ·
            <a class="link-quiet" href="{base}/money/settings/ledgers/convert">Convert categories</a
            >
          {:else}
            Nothing to convert
          {/if}
        </dd>
      </dl>
      <div class="switch-form control-row">
        <Field label="Cutover" error={cutoverError} layout="compact">
          <Input type="date" bind:value={cutover} max={localToday()} invalid={!!cutoverError} />
        </Field>
        <Field label="Household ledger" layout="compact">
          <Select bind:value={household} options={householdOptions} fullWidth />
        </Field>
        <Button variant="secondary" onclick={dryRun} loading={planning} loadingLabel="Running…"
          >Dry run</Button
        >
      </div>
      <p class="caption switch-note">
        The cutover is today or earlier. The business ledger keeps what Monarch booked before it and
        books from it on.
      </p>
      {#if planError}
        <Alert appearance="inline" variant="danger">{planError}</Alert>
      {/if}
    </Card>

    {#if plan}
      <Card title="Dry run result">
        {#if stale}
          <Alert appearance="inline" variant="info">
            An account was mapped since this dry run. Run the dry run again before switching.
          </Alert>
        {/if}
        {#if plan.problems.length > 0}
          <Alert appearance="inline" variant="danger" title="Not ready to switch">
            {@render problemList(plan.problems)}
          </Alert>
        {/if}
        {#if plan.notices.length > 0}
          <Alert appearance="inline" variant="info">
            <ul class="list-reset">
              {#each plan.notices as notice, i (i)}<li>{sentence(notice.message)}</li>{/each}
            </ul>
          </Alert>
        {/if}

        <h3>What the switch writes</h3>
        <dl class="kv switch-facts">
          {#each plan.routes as route (route.ledger)}
            <dt>{route.ledger}</dt>
            <dd>{routeText(route)}</dd>
          {/each}
          {#if plan.include_rules.length > 0}
            <dt>Business tag</dt>
            <dd class="hstack wrap">
              {#each plan.include_rules as rule (rule.tag)}<code class="code-chip">#{rule.tag}</code
                >{/each}
              <span class="muted">adds #business</span>
            </dd>
          {/if}
          {#if plan.rescope.length > 0}
            <dt>Rules scoped</dt>
            <dd>
              {#each plan.rescope as rule, i (rule.id)}{#if i > 0},
                {/if}{rule.name || `Rule ${rule.id}`} to {rule.ledger}{/each}
            </dd>
          {/if}
        </dl>
        <p class="caption switch-note">
          The first sync would read {plan.first_sync.fetched} transactions from Monarch, and {plan
            .resync.rows} stored transactions would be booked again under the new routes.
        </p>

        {#if plan.accounts.length > 0}
          <h3 id={SWITCH_ACCOUNTS_ANCHOR}>Monarch accounts</h3>
          <ul class="divided-list">
            {#each plan.accounts as account, i (account.source_account ?? `name-${i}`)}
              <li class="account-row">
                <div class="vstack account-text" style:--vstack-gap="0">
                  <span class="hstack wrap">
                    <span class="title-card">{account.label || account.source_account}</span>
                    {#if account.ready}
                      <Badge size="sm" variant="success">Mapped</Badge>
                    {:else if account.seen}
                      <Badge size="sm" variant="warn">Not mapped</Badge>
                    {:else}
                      <Badge size="sm" variant="neutral">Not seen</Badge>
                    {/if}
                  </span>
                  {#each Object.entries(account.ledgers) as [ledger, contra] (ledger)}
                    <span class="caption"
                      >{ledger}: <code>{contra}</code>{account.suggested.includes(ledger)
                        ? ' (suggested)'
                        : ''}</span
                    >
                  {/each}
                </div>
                {#if account.source_account && !account.ready}
                  <Button
                    variant="secondary"
                    size="sm"
                    onclick={() => startMap(account)}
                    ariaLabel="Map {account.label || account.source_account}">Map</Button
                  >
                {/if}
              </li>
            {/each}
          </ul>
        {/if}

        {#snippet footer()}
          <Button
            variant="primary"
            onclick={() => {
              applyProblems = [];
              confirmOpen = true;
            }}
            disabled={!plan?.ready || stale}>Switch to the store</Button
          >
        {/snippet}
      </Card>
    {/if}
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
        Are you sure you want to switch Monarch to the transaction store from {plan?.cutover}? The
        Monarch profiles stop syncing, and there is no switching back.
      </p>
    {/if}
  {/snippet}
</ConfirmDialog>

{#if mapping}
  <FormModal
    bind:open={mapOpen}
    title="Map {mapping.label || mapping.source_account}"
    description="The import account its Monarch rows book against in each ledger."
    width="480px"
    onSubmit={saveMap}
    onCancel={() => (mapping = null)}
  >
    <div class="vstack" style:--vstack-gap="var(--space-2)">
      <Field label="Label" optional error={mapErrors.label}>
        <Input bind:value={mapForm.label} autocomplete="off" invalid={!!mapErrors.label} />
      </Field>
      {#each mapLedgers as ledger (ledger)}
        <Field label="Account in {ledger}" optional error={mapErrors[`ledgers.${ledger}`]}>
          <Input
            value={mapForm.ledgers[ledger] ?? ''}
            oninput={(e) => (mapForm.ledgers[ledger] = e.currentTarget.value)}
            monospace
            autocomplete="off"
            invalid={!!mapErrors[`ledgers.${ledger}`]}
          />
        </Field>
      {/each}
      <Checkbox
        bind:checked={mapForm.business}
        label="Business account"
        description="Adds a rule tagging every row of this account #business, so it books into the business ledger as well."
      />
      {#if mapErrors.business}<p class="form-error map-error">{mapErrors.business}</p>{/if}
    </div>
  </FormModal>
{/if}

<style>
  .switch-facts {
    font-size: var(--text-sm);
  }

  .switch-note,
  .confirm-text,
  .map-error {
    margin: 0;
  }

  .problem-list {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }

  .switch-form {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-end;
    gap: var(--space-2);
  }

  .account-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .account-text {
    min-width: 0;
  }
</style>
