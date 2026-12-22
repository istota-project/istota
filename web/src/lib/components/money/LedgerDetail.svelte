<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    Button,
    Card,
    Checkbox,
    EmptyState,
    Field,
    FormModal,
    Input,
    LoadState,
  } from '@minot/ui';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import {
    ApiError,
    getCategories,
    getImportAccounts,
    getLedgerRoutes,
    getLedgerSettings,
    getLedgers,
    getTags,
    getTransactionRules,
    setShowTransfers,
    setTaxLedger,
    updateCategory,
    updateImportAccount,
    type Category,
    type ImportAccount,
    type LedgerRoutesView,
    type LedgerSettingsRow,
    type Tag,
    type TransactionRule,
  } from '$lib/money/api';
  import { fieldError } from '$lib/money/categories';
  import { describeRule } from '$lib/money/rules';
  import LedgerRouteForm from './LedgerRouteForm.svelte';
  import RuleSentence from './RuleSentence.svelte';
  import TransactionRuleEditor from './TransactionRuleEditor.svelte';

  /**
   * One ledger as it sees the shared settings: what it takes, the account
   * each category and import account books in it, and the rules that act in
   * it alone. A view, not a second rule set: every edit goes through the
   * writer the Ledgers, Categories and Transactions sections use, and the
   * rules every ledger shares are counted and left on the Transactions page.
   */
  interface Props {
    /** The ledger's name, as the URL carries it. */
    name: string;
  }

  let { name }: Props = $props();

  const NOTICE = { key: 'money:ledger-page' };

  let ledgers: LedgerSettingsRow[] = $state([]);
  let routesView = $state<LedgerRoutesView | null>(null);
  let categories: Category[] = $state([]);
  let accounts: ImportAccount[] = $state([]);
  let rules: TransactionRule[] = $state([]);
  let tags: Tag[] = $state([]);
  let ledgerNames: string[] = $state([]);
  let loaded = $state(false);
  let loadError = $state('');

  const key = $derived(name.toLowerCase());
  const ledger = $derived(ledgers.find((l) => l.name.toLowerCase() === key) ?? null);
  const route = $derived(routesView?.routes.find((r) => r.ledger === key) ?? null);
  const shownCategories = $derived(categories.filter((c) => !c.archived));

  async function load() {
    try {
      const [settings, routes, categoryResp, accountResp, ruleResp, tagResp] = await Promise.all([
        getLedgerSettings(),
        getLedgerRoutes(),
        getCategories(),
        getImportAccounts(),
        // 409 until the one-time rule migration has run; the page works without rules.
        getTransactionRules().catch((e) => {
          if (e instanceof ApiError && e.status === 409) return { rules: [] };
          throw e;
        }),
        getTags(),
      ]);
      ledgers = settings.ledgers;
      routesView = routes;
      categories = categoryResp.categories;
      accounts = accountResp.import_accounts;
      rules = ruleResp.rules;
      tags = tagResp.tags;
      loadError = '';
    } catch (e) {
      loadError = e instanceof Error ? e.message : 'Failed to load the ledger';
    } finally {
      loaded = true;
    }
  }

  onMount(async () => {
    await load();
    // The rule editor works without them: no configured names in its ledger pickers.
    try {
      ledgerNames = await getLedgers();
    } catch {
      ledgerNames = [];
    }
  });

  function takesLabel(row: LedgerSettingsRow): string {
    if (row.takes === 'tagged') return `Transactions tagged #${row.tag}`;
    if (row.takes === 'none') return 'Nothing';
    if (routesView?.default_route?.ledger === key) return 'Everything (default)';
    return 'Everything';
  }

  function plural(n: number, one: string, many: string): string {
    return `${n} ${n === 1 ? one : many}`;
  }

  /** What points at the ledger, each with where it is edited ('' for nowhere). */
  function usage(row: LedgerSettingsRow): { text: string; href: string }[] {
    const c = row.counts;
    const ledgersPage = `${base}/money/settings/ledgers`;
    const parts = [
      c.monarch_profiles > 0 && {
        text: plural(c.monarch_profiles, 'Monarch profile', 'Monarch profiles'),
        href: `${ledgersPage}#monarch`,
      },
      c.import_accounts > 0 && {
        text: plural(c.import_accounts, 'import account', 'import accounts'),
        href: `${ledgersPage}#import-accounts`,
      },
      c.category_overrides > 0 && {
        text: plural(c.category_overrides, 'category override', 'category overrides'),
        href: `${base}/money/settings/categories`,
      },
      c.bookings.booked > 0 && { text: `${c.bookings.booked} booked`, href: '' },
      c.bookings.held > 0 && { text: `${c.bookings.held} held`, href: '' },
    ];
    return parts.filter((p) => !!p);
  }

  // ----- what it takes -----

  let editingRoute = $state(false);

  async function routeSaved(view: LedgerRoutesView) {
    routesView = view;
    editingRoute = false;
    await load();
  }

  // ----- taxes -----

  const otherTaxLedger = $derived(
    ledgers.find((l) => l.tax_ledger && l.name.toLowerCase() !== key) ?? null,
  );
  let savingTax = $state(false);

  async function toggleTaxLedger(enabled: boolean) {
    if (!ledger) return;
    savingTax = true;
    try {
      const view = await setTaxLedger(ledger.name, enabled);
      ledgers = view.ledgers;
      notifySuccess(
        enabled
          ? `Tax calculations now read ${ledger.name}`
          : `No ledger is used for tax calculations`,
        NOTICE,
      );
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to change the tax ledger', NOTICE);
      await load();
    } finally {
      savingTax = false;
    }
  }

  // ----- transactions page -----

  let savingTransfers = $state(false);

  async function toggleTransfers(enabled: boolean) {
    if (!ledger) return;
    savingTransfers = true;
    try {
      const view = await setShowTransfers(ledger.name, enabled);
      ledgers = view.ledgers;
      notifySuccess(
        enabled
          ? `Transactions now lists transfers in ${ledger.name}`
          : `Transactions no longer lists transfers in ${ledger.name}`,
        NOTICE,
      );
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to change the setting', NOTICE);
      await load();
    } finally {
      savingTransfers = false;
    }
  }

  // ----- account mapping -----

  type Target = { kind: 'category'; item: Category } | { kind: 'account'; item: ImportAccount };

  let target = $state<Target | null>(null);
  let targetOpen = $state(false);
  let targetValue = $state('');
  let targetError = $state('');

  function targetLabel(t: Target): string {
    return t.kind === 'category' ? t.item.label : t.item.label || t.item.source_account;
  }

  function startEdit(t: Target) {
    targetError = '';
    targetValue = (t.kind === 'category' ? t.item.ledger_accounts[key] : t.item.ledgers[key]) ?? '';
    target = t;
    targetOpen = true;
  }

  /** The map with this ledger's entry set, or dropped when blank. */
  function withThisLedger(map: Record<string, string>, value: string): Record<string, string> {
    const next = { ...map };
    if (value.trim()) next[key] = value.trim();
    else delete next[key];
    return next;
  }

  async function saveTarget() {
    const t = target;
    if (!t) return;
    targetError = '';
    try {
      if (t.kind === 'category') {
        await updateCategory(t.item.id, {
          ledger_accounts: withThisLedger(t.item.ledger_accounts, targetValue),
        });
      } else {
        await updateImportAccount(t.item.id, {
          ledgers: withThisLedger(t.item.ledgers, targetValue),
        });
      }
    } catch (e) {
      const refusal = fieldError(e);
      if (refusal) {
        targetError = refusal.message;
        return false;
      }
      throw e;
    }
    notifySuccess(`Saved ${targetLabel(t)} in ${name}`, NOTICE);
    target = null;
    await load();
  }

  // ----- rules -----

  function actsHere(rule: TransactionRule): boolean {
    return (rule.actions ?? []).some(
      (a) => (a.type === 'skip' || a.type === 'book') && a.ledger?.toLowerCase() === key,
    );
  }

  function ledgerScoped(rule: TransactionRule): boolean {
    return (rule.actions ?? []).some((a) => (a.type === 'skip' || a.type === 'book') && !!a.ledger);
  }

  const ownRules = $derived(rules.filter(actsHere));
  const sharedCount = $derived(rules.filter((r) => !ledgerScoped(r)).length);

  let newRule = $state<TransactionRule | null>(null);

  function startRule() {
    const now = new Date().toISOString();
    newRule = {
      id: 0,
      name: '',
      source: '',
      priority: 100,
      enabled: true,
      origin: 'user',
      note: '',
      hint: false,
      conditions: [],
      actions: [{ type: 'book', ledger: ledger?.name ?? name, slot: 'posting', account: '' }],
      created_at: now,
      updated_at: now,
    };
  }

  async function ruleSaved(rule: TransactionRule) {
    newRule = null;
    notifySuccess(`Saved rule ${rule.id}`, NOTICE);
    await load();
  }
</script>

<LoadState loading={!loaded} error={loadError} onRetry={load}>
  {#if !ledger}
    <EmptyState actionLabel="Back to Ledgers" actionHref="{base}/money/settings/ledgers"
      >No ledger is named {name}.</EmptyState
    >
  {:else}
    <Card
      title="What it takes"
      description="Which imported transactions book into this ledger, and from when."
    >
      {#snippet actions()}
        <Button
          variant="secondary"
          size="sm"
          onclick={() => (editingRoute = true)}
          ariaLabel="Edit what {ledger.name} takes">Edit</Button
        >
      {/snippet}
      <dl class="kv detail-facts">
        <dt>Takes</dt>
        <dd>{takesLabel(ledger)}</dd>
        {#if ledger.takes !== 'none'}
          <dt>Default contra</dt>
          <dd>
            {#if ledger.default_contra}<code class="code-chip">{ledger.default_contra}</code
              >{:else}<span class="muted">none</span>{/if}
          </dd>
          <dt>Books from</dt>
          <dd>
            {#if route?.books_from}{route.books_from}{:else}<span class="muted">every date</span
              >{/if}
          </dd>
        {/if}
        {#if route?.adopts_profile}
          <dt>Adopts</dt>
          <dd>
            The Monarch profile <span>{route.adopts_profile}</span>: what it booked stays as it is
          </dd>
        {/if}
        {#if ledger.takes === 'tagged'}
          <dt>Classifier tags</dt>
          <dd>
            {ledger.hold_model_routing
              ? 'Held for review until you accept them'
              : 'Booked when the classifier adds the tag'}
          </dd>
        {/if}
        {#if usage(ledger).length > 0}
          <dt>Used by</dt>
          <dd>
            {#each usage(ledger) as part, i (part.text)}
              {#if i > 0}<span class="muted"> · </span>{/if}
              {#if part.href}<a class="link-quiet" href={part.href}>{part.text}</a>{:else}<span
                  >{part.text}</span
                >{/if}
            {/each}
          </dd>
        {/if}
      </dl>
    </Card>

    <Card
      title="Transactions page"
      description="What the Transactions page lists for this ledger when no account is selected."
    >
      <Checkbox
        label="Show transfers in Transactions"
        description="List entries that move money between accounts, like transfers and card payments, along with income and expenses."
        checked={ledger.show_transfers}
        disabled={savingTransfers}
        onchange={(checked: boolean) => void toggleTransfers(checked)}
      />
    </Card>

    <Card
      title="Taxes"
      description="The quarterly tax estimate reads self-employment income from one ledger, whatever ledger the header has selected."
    >
      <Checkbox
        label="Use for tax calculations"
        description={ledger.archived_at
          ? 'An archived ledger cannot be used for tax calculations.'
          : !ledger.tax_ledger && otherTaxLedger
            ? `Now ${otherTaxLedger.name}. Turning this on moves it here.`
            : ledger.tax_ledger
              ? undefined
              : 'No ledger is used now, so the estimate counts no self-employment income.'}
        checked={ledger.tax_ledger}
        disabled={savingTax || !!ledger.archived_at}
        onchange={(checked: boolean) => void toggleTaxLedger(checked)}
      />
      {#if ledger.tax_ledger}
        <p class="caption">
          <a class="link-quiet" href="{base}/money/settings/taxes"
            >Choose which of its accounts count as self-employment</a
          >
        </p>
      {/if}
    </Card>

    <Card
      title="Account mapping"
      description="The account each category and each import account books in this ledger. A category with no account of its own here books its default account."
    >
      <h3>Categories</h3>
      <div class="table-scroll">
        <table class="table table--flush">
          <thead>
            <tr>
              <th>Category</th>
              <th class="col-grow">Account in {ledger.name}</th>
              <th class="col-actions"><span class="visually-hidden">Actions</span></th>
            </tr>
          </thead>
          <tbody>
            {#each shownCategories as category (category.id)}
              <tr>
                <td>{category.label}</td>
                <td class="col-grow">
                  {#if category.ledger_accounts[key]}
                    <code class="code-chip">{category.ledger_accounts[key]}</code>
                  {:else}
                    <code class="code-chip">{category.account}</code>
                    <span class="caption">default</span>
                  {/if}
                </td>
                <td class="col-actions">
                  <Button
                    variant="secondary"
                    size="sm"
                    onclick={() => startEdit({ kind: 'category', item: category })}
                    ariaLabel="Edit {category.label}">Edit</Button
                  >
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>

      <h3>Import accounts</h3>
      {#if accounts.length === 0}
        <EmptyState size="sm">No import accounts yet.</EmptyState>
      {:else}
        <div class="table-scroll">
          <table class="table table--flush">
            <thead>
              <tr>
                <th>Import account</th>
                <th class="col-grow">Account in {ledger.name}</th>
                <th class="col-actions"><span class="visually-hidden">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              {#each accounts as account (account.id)}
                <tr>
                  <td>{account.label || account.source_account}</td>
                  <td class="col-grow">
                    {#if account.ledgers[key]}
                      <code class="code-chip">{account.ledgers[key]}</code>
                    {:else if ledger.default_contra}
                      <code class="code-chip">{ledger.default_contra}</code>
                      <span class="caption">route default</span>
                    {:else}
                      <span class="muted">none</span>
                    {/if}
                  </td>
                  <td class="col-actions">
                    <Button
                      variant="secondary"
                      size="sm"
                      onclick={() => startEdit({ kind: 'account', item: account })}
                      ariaLabel="Edit {account.label || account.source_account}">Edit</Button
                    >
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      {/if}
    </Card>

    <Card
      title="Rules that act only here"
      description="Rules that book an account or skip a transaction in this ledger alone."
    >
      {#snippet actions()}
        <Button variant="primary" size="sm" onclick={startRule}>Add a rule for this ledger</Button>
      {/snippet}
      {#if ownRules.length === 0}
        <EmptyState size="sm">No rule acts only in {ledger.name}.</EmptyState>
      {:else}
        <ul class="divided-list">
          {#each ownRules as rule (rule.id)}
            <li>
              {#if rule.name}
                <span class="title-card">{rule.name}</span>
              {:else}
                <RuleSentence description={describeRule(rule, categories, tags)} />
              {/if}
            </li>
          {/each}
        </ul>
      {/if}
      <p class="caption shared-line">
        {sharedCount}
        {sharedCount === 1
          ? 'shared rule classifies every transaction'
          : 'shared rules classify every transaction'}; see
        <a class="link-quiet" href="{base}/money/settings/transactions">Rules</a>.
      </p>
    </Card>
  {/if}
</LoadState>

{#if editingRoute && ledger}
  <LedgerRouteForm
    {ledger}
    {routesView}
    {tags}
    onSaved={routeSaved}
    onCancel={() => (editingRoute = false)}
  />
{/if}

{#if target}
  <FormModal
    bind:open={targetOpen}
    title="{targetLabel(target)} in {name}"
    width="440px"
    onSubmit={saveTarget}
    onCancel={() => (target = null)}
  >
    <Field
      label="Account in {name}"
      optional
      error={targetError}
      description={target.kind === 'category'
        ? `Blank books the default account, ${target.item.account}.`
        : ledger?.default_contra
          ? `Blank books the route's default contra, ${ledger.default_contra}.`
          : 'Blank leaves this ledger without an account for it.'}
    >
      <Input bind:value={targetValue} monospace autocomplete="off" invalid={!!targetError} />
    </Field>
  </FormModal>
{/if}

{#if newRule}
  <TransactionRuleEditor
    rule={newRule}
    mode="new"
    {categories}
    {tags}
    ledgers={ledgerNames}
    {rules}
    onSaved={ruleSaved}
    onCancel={() => (newRule = null)}
    onCategoryCreated={(c) => (categories = [...categories, c])}
  />
{/if}

<style>
  .detail-facts {
    font-size: var(--text-sm);
  }

  .shared-line {
    margin: 0;
  }
</style>
