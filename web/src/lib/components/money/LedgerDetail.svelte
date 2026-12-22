<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import { Button, Card, Checkbox, EmptyState, Field, Input, LoadState, Select } from '@minot/ui';
  import { createDraft } from '@minot/ui/ui/draft.svelte';
  import { useHeaderSave } from '@minot/ui/stores/headerSave';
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
    replaceLedgerRoutes,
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
  import {
    ROUTE_FIELDS,
    mergedRoute,
    othersRoute,
    refusedRouteField,
    routesWithLedger,
    type RouteForm,
  } from '$lib/money/ledgerRoutes';
  import { describeRule } from '$lib/money/rules';
  import RuleSentence from './RuleSentence.svelte';
  import TransactionRuleEditor from './TransactionRuleEditor.svelte';

  /**
   * One ledger's settings: what it takes from imports, whether it lists
   * transfers and feeds the tax estimate, the account each category and import
   * account books in it, and the rules that act in it alone.
   *
   * Everything but the rules is held as edits until the app bar's Save, and
   * each part goes through the writer its own section uses. A part that is
   * refused keeps its edits and stays unsaved; the others land. A rule is a
   * record with its own editor, and the rules every ledger shares are counted
   * and left on the Transactions page.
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

  /** Read everything again, keeping the edits `saved` does not hold. */
  async function load(saved: Partial<LedgerForm> = {}) {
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
      syncForm(saved);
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

  // ----- the form -----

  interface LedgerForm extends RouteForm {
    show_transfers: boolean;
    tax_ledger: boolean;
  }
  type FormKey = keyof LedgerForm;

  const form = createDraft<LedgerForm>({
    takes: 'none',
    tag: '',
    default_contra: '',
    hold_model_routing: true,
    books_from: '',
    show_transfers: false,
    tax_ledger: false,
  });
  let errors: Partial<Record<FormKey, string>> = $state({});
  let saving = $state(false);

  /**
   * Take the loaded ledger as saved, laying the unsaved edits back over it.
   * `saved` holds the values just written: a field that no longer matches was
   * edited while the save ran, and is still an edit.
   */
  function syncForm(saved: Partial<LedgerForm>) {
    if (!ledger) return;
    const edits: Partial<LedgerForm> = { ...form.changed() };
    for (const field of Object.keys(saved) as FormKey[]) {
      if (form.value[field] === saved[field]) delete edits[field];
      else Object.assign(edits, { [field]: form.value[field] });
    }
    form.reset({
      takes: ledger.takes,
      tag: ledger.tag,
      default_contra: ledger.default_contra,
      hold_model_routing: ledger.hold_model_routing,
      books_from: ledger.books_from ?? route?.books_from ?? '',
      show_transfers: ledger.show_transfers,
      tax_ledger: ledger.tax_ledger,
    });
    Object.assign(form.value, edits);
  }

  const takesOptions = [
    { value: 'all', label: 'Everything' },
    { value: 'tagged', label: 'Transactions with a tag' },
    { value: 'none', label: 'Nothing' },
  ];

  const tagOptions = $derived.by(() => {
    const names = tags.filter((t) => !t.archived).map((t) => t.name);
    const current = form.value.tag;
    if (current && !names.includes(current)) names.push(current);
    return names.map((tag) => ({ value: tag, label: `#${tag}` }));
  });

  const missingTag = $derived(form.value.takes === 'tagged' && !form.value.tag);
  const missingContra = $derived(
    form.value.takes === 'tagged' && !form.value.default_contra.trim(),
  );

  // With no other ledger routing, the server gives the first one everything.
  const mustTake = $derived(
    form.value.takes === 'none' &&
      !!ledger?.default &&
      !!routesView &&
      !othersRoute(routesView, key),
  );
  const unsaveable = $derived(missingTag || missingContra || mustTake);

  const otherTaxLedger = $derived(
    ledgers.find((l) => l.tax_ledger && l.name.toLowerCase() !== key) ?? null,
  );
  const taxDescription = $derived.by(() => {
    if (ledger?.archived_at) return 'An archived ledger cannot be used for tax calculations.';
    if (otherTaxLedger) {
      return form.value.tax_ledger
        ? `Saving moves it here from ${otherTaxLedger.name}.`
        : `Now ${otherTaxLedger.name}. Turning this on moves it here.`;
    }
    if (form.value.tax_ledger) return undefined;
    return 'With no ledger used, the estimate counts no self-employment income.';
  });

  // ----- account mapping -----

  type Target = { kind: 'category'; item: Category } | { kind: 'account'; item: ImportAccount };

  // Typed accounts by row, each held until it is saved.
  let accountEdits: Record<string, string> = $state({});
  let accountErrors: Record<string, string> = $state({});

  const targets = $derived<Target[]>([
    ...shownCategories.map((item) => ({ kind: 'category' as const, item })),
    ...accounts.map((item) => ({ kind: 'account' as const, item })),
  ]);
  const changedTargets = $derived(
    targets.filter((t) => accountValue(t).trim() !== storedAccount(t)),
  );

  function targetId(t: Target): string {
    return `${t.kind}:${t.item.id}`;
  }

  function targetLabel(t: Target): string {
    return t.kind === 'category' ? t.item.label : t.item.label || t.item.source_account;
  }

  function storedAccount(t: Target): string {
    return (t.kind === 'category' ? t.item.ledger_accounts[key] : t.item.ledgers[key]) ?? '';
  }

  function accountValue(t: Target): string {
    return accountEdits[targetId(t)] ?? storedAccount(t);
  }

  /** What a blank row books: the category's default, or the ledger's contra. */
  function fallbackAccount(t: Target): string {
    if (t.kind === 'category') return t.item.account;
    return (form.value.takes !== 'none' && form.value.default_contra.trim()) || 'No account';
  }

  /** The map with this ledger's entry set, or dropped when blank. */
  function withThisLedger(map: Record<string, string>, value: string): Record<string, string> {
    const next = { ...map };
    if (value) next[key] = value;
    else delete next[key];
    return next;
  }

  // ----- save -----

  async function saveRoute(changed: Partial<LedgerForm>) {
    // The list is written whole, so it is read again first: any ledger's route
    // may have changed since this page opened.
    const current = await getLedgerRoutes();
    const merged = mergedRoute(current, key, changed);
    const routes = routesWithLedger(current, key, merged, 'books_from' in changed);
    try {
      await replaceLedgerRoutes(routes);
    } catch (e) {
      const refusal = fieldError(e);
      const field = refusal && refusedRouteField(refusal.field, routes, key);
      if (refusal && field) errors[field] = refusal.message;
      throw e;
    }
  }

  /**
   * The rows as stored now. A write replaces a row's accounts in every ledger,
   * so it starts from these rather than from what the page loaded.
   */
  async function readTargets(rows: Target[]): Promise<Target[]> {
    const [categoryResp, accountResp] = await Promise.all([
      rows.some((t) => t.kind === 'category') ? getCategories() : null,
      rows.some((t) => t.kind === 'account') ? getImportAccounts() : null,
    ]);
    return rows.map((t): Target => {
      if (t.kind === 'category') {
        const item = categoryResp?.categories.find((c) => c.id === t.item.id);
        return item ? { kind: 'category', item } : t;
      }
      const item = accountResp?.import_accounts.find((a) => a.id === t.item.id);
      return item ? { kind: 'account', item } : t;
    });
  }

  async function saveAccount(t: Target, value: string) {
    try {
      if (t.kind === 'category') {
        await updateCategory(t.item.id, {
          ledger_accounts: withThisLedger(t.item.ledger_accounts, value),
        });
      } else {
        await updateImportAccount(t.item.id, { ledgers: withThisLedger(t.item.ledgers, value) });
      }
    } catch (e) {
      const refusal = fieldError(e);
      if (refusal) accountErrors[targetId(t)] = refusal.message;
      throw e;
    }
  }

  /** Every failed part with its reason, the parts sharing one named together. */
  function describeFailures(failures: { label: string; message: string }[]): string {
    const byMessage = new Map<string, string[]>();
    for (const { label, message } of failures) {
      byMessage.set(message, [...(byMessage.get(message) ?? []), label]);
    }
    return [...byMessage].map(([message, labels]) => `${labels.join(', ')}: ${message}`).join('; ');
  }

  async function save() {
    if (saving || !ledger || unsaveable) return;
    saving = true;
    errors = {};
    accountErrors = {};
    const ledgerName = ledger.name;
    // Fields stay editable while the save runs, so it works from what they
    // held when it started.
    const sent: LedgerForm = { ...form.value };
    const changed: Partial<LedgerForm> = { ...form.changed() };
    const rows = [...changedTargets];
    const sentAccounts = Object.fromEntries(rows.map((t) => [targetId(t), accountValue(t)]));
    const saved: Partial<LedgerForm> = {};
    const savedAccounts: string[] = [];
    const failures: { label: string; message: string }[] = [];

    async function attempt(label: string, write: () => Promise<unknown>, onSaved: () => void) {
      try {
        await write();
        onSaved();
      } catch (e) {
        failures.push({ label, message: e instanceof Error ? e.message : 'save failed' });
      }
    }

    try {
      if (ROUTE_FIELDS.some((field) => field in changed)) {
        await attempt(
          'What it takes',
          () => saveRoute(changed),
          () => {
            for (const field of ROUTE_FIELDS) Object.assign(saved, { [field]: sent[field] });
          },
        );
      }
      if ('show_transfers' in changed) {
        await attempt(
          'Show transfers',
          () => setShowTransfers(ledgerName, sent.show_transfers),
          () => (saved.show_transfers = sent.show_transfers),
        );
      }
      if ('tax_ledger' in changed) {
        await attempt(
          'Use for tax calculations',
          () => setTaxLedger(ledgerName, sent.tax_ledger),
          () => (saved.tax_ledger = sent.tax_ledger),
        );
      }
      let current: Target[] = [];
      if (rows.length > 0) {
        await attempt(
          'Account mapping',
          async () => (current = await readTargets(rows)),
          () => {},
        );
      }
      for (const target of current) {
        const id = targetId(target);
        await attempt(
          targetLabel(target),
          () => saveAccount(target, sentAccounts[id].trim()),
          () => savedAccounts.push(id),
        );
      }
      await load(saved);
      for (const id of savedAccounts) {
        if (accountEdits[id] === sentAccounts[id]) delete accountEdits[id];
      }
    } finally {
      saving = false;
    }
    if (failures.length > 0) {
      notifyError(
        `Some changes to ${ledgerName} were not saved. ${describeFailures(failures)}`,
        NOTICE,
      );
    } else {
      notifySuccess(`Saved ${ledgerName}`, NOTICE);
    }
  }

  useHeaderSave(() =>
    ledger && !loadError
      ? {
          dirty: form.dirty || changedTargets.length > 0,
          saving,
          save,
          disabled: unsaveable,
        }
      : null,
  );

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

<LoadState loading={!loaded} error={loadError} onRetry={() => load()}>
  {#if !ledger}
    <EmptyState actionLabel="Back to Ledgers" actionHref="{base}/money/settings/ledgers"
      >No ledger is named {name}.</EmptyState
    >
  {:else}
    <Card
      title="What it takes"
      description="Which imported transactions book into this ledger, and from when."
    >
      <Field
        label="Takes"
        layout="inline"
        error={errors.takes}
        warning={mustTake
          ? 'The first ledger takes everything until another ledger takes something. Set another one first.'
          : undefined}
        description={routesView?.default_route?.ledger === key && form.value.takes === 'all'
          ? 'The default while no ledger has been told what to take.'
          : undefined}
      >
        <Select bind:value={form.value.takes} options={takesOptions} fullWidth />
      </Field>
      {#if form.value.takes === 'tagged'}
        <Field
          label="Tag"
          layout="inline"
          error={errors.tag}
          warning={missingTag
            ? tagOptions.length === 0
              ? 'Create a tag under Categories first.'
              : 'Pick a tag to save.'
            : undefined}
        >
          <Select
            bind:value={form.value.tag}
            options={tagOptions}
            placeholder="Pick a tag"
            fullWidth
          />
        </Field>
      {/if}
      {#if form.value.takes !== 'none'}
        <Field
          label="Default contra account"
          layout="inline"
          optional={form.value.takes !== 'tagged'}
          error={errors.default_contra}
          warning={missingContra ? 'A ledger that takes a tag needs one to save.' : undefined}
          description="Where the other side books when an import account names no account for this ledger."
        >
          <Input
            bind:value={form.value.default_contra}
            monospace
            autocomplete="off"
            placeholder="Equity:Owner-Contributions"
            invalid={!!errors.default_contra}
          />
        </Field>
        <Field
          label="Books from"
          layout="inline"
          optional
          error={errors.books_from}
          description="An imported row dated before it is held for review just before the date and left out before that, unless you book it into this ledger yourself."
        >
          <Input type="date" bind:value={form.value.books_from} invalid={!!errors.books_from} />
        </Field>
      {/if}
      {#if form.value.takes === 'tagged'}
        <Field
          label="Hold classifier tags"
          layout="inline"
          checkbox
          description="A tag the classifier added waits for review until you accept it. A tag from one of your rules always books at once."
        >
          <Checkbox bind:checked={form.value.hold_model_routing} />
        </Field>
      {/if}
      {#if route?.adopts_profile || usage(ledger).length > 0}
        <dl class="kv detail-facts">
          {#if route?.adopts_profile}
            <dt>Adopts</dt>
            <dd>
              The Monarch profile <span>{route.adopts_profile}</span>: what it booked stays as it is
            </dd>
          {/if}
          {#if usage(ledger).length > 0}
            <dt>Used by</dt>
            <dd>
              {#each usage(ledger) as part, i (part.text)}
                {#if i > 0}<span class="muted">{' · '}</span>{/if}
                {#if part.href}<a class="link-quiet" href={part.href}>{part.text}</a>{:else}<span
                    >{part.text}</span
                  >{/if}
              {/each}
            </dd>
          {/if}
        </dl>
      {/if}
    </Card>

    <Card
      title="Transactions page"
      description="What the Transactions page lists for this ledger when no account is selected."
    >
      <Checkbox
        label="Show transfers in Transactions"
        description="List entries that move money between accounts, like transfers and card payments, along with income and expenses."
        bind:checked={form.value.show_transfers}
      />
    </Card>

    <Card
      title="Taxes"
      description="The quarterly tax estimate reads self-employment income from one ledger, whatever ledger the header has selected."
    >
      <Checkbox
        label="Use for tax calculations"
        description={taxDescription}
        bind:checked={form.value.tax_ledger}
        disabled={!!ledger.archived_at}
      />
      {#if ledger.tax_ledger}
        <p class="caption">
          <a class="link-quiet" href="{base}/money/settings/taxes"
            >Choose which of its accounts count as self-employment</a
          >
        </p>
      {/if}
    </Card>

    {#snippet accountRow(target: Target)}
      {@const id = targetId(target)}
      <li>
        <Field label={targetLabel(target)} layout="inline" error={accountErrors[id]}>
          <Input
            value={accountValue(target)}
            oninput={(e) => (accountEdits[id] = e.currentTarget.value)}
            monospace
            autocomplete="off"
            placeholder={fallbackAccount(target)}
            invalid={!!accountErrors[id]}
          />
        </Field>
      </li>
    {/snippet}

    <Card
      title="Account mapping"
      description="The account each category and each import account books in this ledger. Leave one blank to book the account shown in grey: the category's default, or this ledger's default contra."
    >
      <h3>Categories</h3>
      <ul class="divided-list">
        {#each targets.filter((t) => t.kind === 'category') as target (target.item.id)}
          {@render accountRow(target)}
        {/each}
      </ul>

      <h3>Import accounts</h3>
      {#if accounts.length === 0}
        <EmptyState size="sm">No import accounts yet.</EmptyState>
      {:else}
        <ul class="divided-list">
          {#each targets.filter((t) => t.kind === 'account') as target (target.item.id)}
            {@render accountRow(target)}
          {/each}
        </ul>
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
