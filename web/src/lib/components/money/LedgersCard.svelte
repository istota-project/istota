<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    Alert,
    Badge,
    Button,
    Card,
    ConfirmDialog,
    Disclosure,
    Field,
    FormModal,
    Input,
    KebabMenu,
    LoadState,
    Select,
    type KebabItem,
  } from '@minot/ui';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import {
    ApiError,
    archiveLedger,
    checkLedger,
    createLedger,
    getLedgerRoutes,
    getLedgerSettings,
    getLedgers,
    getTags,
    setLedgerOrder,
    unarchiveLedger,
    type LedgerReference,
    type LedgerRoute,
    type LedgerRoutesView,
    type LedgerSettingsRow,
    type Tag,
  } from '$lib/money/api';
  import { availableLedgers } from '$lib/money/stores/ledger';
  import { fieldError } from '$lib/money/categories';
  import LedgerRouteForm from './LedgerRouteForm.svelte';

  /**
   * The user's ledgers, in order: which one is the default, what each takes
   * from an import, and what points at it.
   *
   * A ledger is a file; this card creates one, orders them, edits a ledger's
   * route (`LedgerRouteForm`) and archives it. Each ledger's name opens its
   * own page, which shows the same data as that ledger sees it.
   */

  const NOTICE = { key: 'money:ledgers' };

  type Check = { state: 'checking' } | { state: 'ok' } | { state: 'errors'; count: number };

  let ledgers: LedgerSettingsRow[] = $state([]);
  let routesView = $state<LedgerRoutesView | null>(null);
  let tags: Tag[] = $state([]);
  let checks: Record<string, Check> = $state({});
  let loaded = $state(false);
  let loadError = $state('');
  let moving = $state(false);

  const active = $derived(ledgers.filter((l) => l.archived_at === null));
  const archived = $derived(ledgers.filter((l) => l.archived_at !== null));
  const defaultRoute = $derived(routesView?.default_route ?? null);

  async function load() {
    try {
      const [settings, routes] = await Promise.all([getLedgerSettings(), getLedgerRoutes()]);
      ledgers = settings.ledgers;
      routesView = routes;
      loadError = '';
      runChecks(settings.ledgers.filter((l) => l.archived_at === null).map((l) => l.name));
    } catch (e) {
      loadError = e instanceof Error ? e.message : 'Failed to load ledgers';
    } finally {
      loaded = true;
    }
  }

  function runChecks(names: string[]) {
    for (const name of names) {
      checks[name] = { state: 'checking' };
      checkLedger({ ledger: name })
        .then((resp) => {
          const count = resp.error_count ?? 0;
          checks[name] = count > 0 ? { state: 'errors', count } : { state: 'ok' };
        })
        .catch(() => {
          checks[name] = { state: 'errors', count: 0 };
        });
    }
  }

  // The header's ledger picker reads this store once, on the money layout's
  // mount; a ledger added, archived or moved here would not show there until
  // a reload otherwise.
  async function refreshHeader() {
    try {
      availableLedgers.set(await getLedgers());
    } catch {
      // The picker keeps its old list; the page itself is current.
    }
  }

  onMount(async () => {
    await load();
    try {
      tags = (await getTags({ includeArchived: false })).tags;
    } catch {
      tags = [];
    }
  });

  function takesLabel(row: LedgerSettingsRow): string {
    if (row.takes === 'tagged') return `Tagged #${row.tag}`;
    if (row.takes === 'none') return 'Nothing';
    if (defaultRoute && defaultRoute.ledger === row.name.toLowerCase()) {
      return 'Everything (default)';
    }
    return 'Everything';
  }

  function plural(n: number, one: string, many: string): string {
    return `${n} ${n === 1 ? one : many}`;
  }

  // ----- order -----

  async function move(row: LedgerSettingsRow, by: -1 | 1) {
    const names = active.map((l) => l.name);
    const at = names.indexOf(row.name);
    const to = at + by;
    if (at < 0 || to < 0 || to >= names.length) return;
    [names[at], names[to]] = [names[to], names[at]];
    moving = true;
    try {
      const resp = await setLedgerOrder(names);
      ledgers = resp.ledgers;
      routesView = await getLedgerRoutes();
      await refreshHeader();
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Could not change the order', NOTICE);
      await load();
    } finally {
      moving = false;
    }
  }

  // ----- edit route -----

  let editing = $state<LedgerSettingsRow | null>(null);

  async function routeSaved(view: LedgerRoutesView) {
    routesView = view;
    editing = null;
    await load();
  }

  function routeOf(row: LedgerSettingsRow): LedgerRoute | null {
    const key = row.name.toLowerCase();
    return routesView?.routes.find((r) => r.ledger === key) ?? null;
  }

  function pageHref(row: LedgerSettingsRow): string {
    return `${base}/money/settings/ledgers/ledger?name=${encodeURIComponent(row.name)}`;
  }

  // ----- add -----

  let adding = $state(false);
  let addOpen = $state(false);
  let addErrors: Record<string, string> = $state({});
  let checkErrors: string[] = $state([]);
  let newLedger = $state({ name: '', title: '', currency: '', starter: 'empty' });

  const starterOptions = [
    { value: 'empty', label: 'Empty' },
    { value: 'starter', label: 'Starter chart of accounts' },
  ];

  function startAdd() {
    addErrors = {};
    checkErrors = [];
    newLedger = { name: '', title: '', currency: '', starter: 'empty' };
    adding = true;
    addOpen = true;
  }

  async function add() {
    addErrors = {};
    checkErrors = [];
    const name = newLedger.name.trim().toLowerCase();
    try {
      await createLedger({
        name,
        title: newLedger.title.trim() || undefined,
        currency: newLedger.currency.trim() || undefined,
        starter: newLedger.starter === 'starter',
      });
    } catch (e) {
      const refusal = fieldError(e);
      if (refusal) {
        addErrors = { [refusal.field]: refusal.message };
        if (e instanceof ApiError && Array.isArray(e.payload?.errors)) {
          checkErrors = e.payload.errors.map(String);
        }
        return false;
      }
      if (e instanceof ApiError && e.status === 409) {
        addErrors = { name: e.message };
        return false;
      }
      throw e;
    }
    adding = false;
    notifySuccess(`Added ledger ${name}`, NOTICE);
    await load();
    await refreshHeader();
  }

  // ----- archive -----

  const confirmArchive = createConfirm<LedgerSettingsRow>();
  let references: LedgerReference[] = $state([]);

  function askArchive(row: LedgerSettingsRow) {
    references = [];
    confirmArchive.ask(row);
  }

  function describeReference(ref: LedgerReference): string {
    switch (ref.kind) {
      case 'monarch_profile':
        return `The Monarch profile ${ref.name} books into it.`;
      case 'payment_detection':
        return `The company ${ref.company} detects invoice payments in it.`;
      case 'bookings':
        return `${plural(ref.count, 'imported transaction is', 'imported transactions are')} booked or held in it.`;
      case 'only_ledger':
        return 'It is the only ledger not archived.';
    }
  }

  async function archive() {
    const row = confirmArchive.target;
    if (!row) return;
    try {
      await archiveLedger(row.name);
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && Array.isArray(e.payload?.references)) {
        references = e.payload.references;
        return false;
      }
      throw e;
    }
    notifySuccess(`Archived ledger ${row.name}`, NOTICE);
    await load();
    await refreshHeader();
  }

  async function unarchive(row: LedgerSettingsRow) {
    try {
      await unarchiveLedger(row.name);
      notifySuccess(`Unarchived ledger ${row.name}`, NOTICE);
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Could not unarchive', NOTICE);
    }
    await load();
    await refreshHeader();
  }

  function menu(row: LedgerSettingsRow, index: number): KebabItem[] {
    return [
      { label: 'Move up', disabled: index === 0 || moving, onSelect: () => move(row, -1) },
      {
        label: 'Move down',
        disabled: index === active.length - 1 || moving,
        onSelect: () => move(row, 1),
      },
      { label: 'Edit', onSelect: () => (editing = row) },
      { label: 'Open its page', href: pageHref(row) },
      { label: 'Archive', danger: true, onSelect: () => askArchive(row) },
    ];
  }
</script>

{#snippet checkBadge(name: string)}
  {@const check = checks[name]}
  {#if check?.state === 'ok'}
    <Badge size="sm" variant="success">Checks clean</Badge>
  {:else if check?.state === 'errors'}
    <Badge size="sm" variant="danger"
      >{check.count > 0 ? plural(check.count, 'error', 'errors') : 'Check failed'}</Badge
    >
  {:else if check?.state === 'checking'}
    <span class="caption">Checking…</span>
  {/if}
{/snippet}

{#snippet usage(row: LedgerSettingsRow)}
  {@const c = row.counts}
  {@const parts = [
    c.monarch_profiles > 0 && {
      text: plural(c.monarch_profiles, 'Monarch profile', 'Monarch profiles'),
      href: '#monarch-profiles',
    },
    c.import_accounts > 0 && {
      text: plural(c.import_accounts, 'import account', 'import accounts'),
      href: '#import-accounts',
    },
    c.category_overrides > 0 && {
      text: plural(c.category_overrides, 'category override', 'category overrides'),
      href: `${base}/money/settings/categories`,
    },
    c.bookings.booked > 0 && { text: `${c.bookings.booked} booked`, href: '' },
    c.bookings.held > 0 && { text: `${c.bookings.held} held`, href: '' },
  ].filter((p) => !!p)}
  {#if parts.length > 0}
    <dt>Used by</dt>
    <dd>
      {#each parts as part, i (part.text)}
        {#if i > 0}<span class="muted"> · </span>{/if}
        {#if part.href}<a class="link-quiet" href={part.href}>{part.text}</a>{:else}<span
            >{part.text}</span
          >{/if}
      {/each}
    </dd>
  {/if}
{/snippet}

<Card
  title="Ledgers"
  description="Each ledger is a file in your ledgers folder. The first one is the default wherever a ledger is not named, and each says what it takes from a transaction import."
>
  {#snippet actions()}
    <Button variant="primary" size="sm" onclick={startAdd} disabled={!loaded}>Add ledger</Button>
  {/snippet}
  <LoadState scope="card" loading={!loaded} error={loadError} onRetry={load}>
    <ul class="divided-list">
      {#each active as row, index (row.name)}
        <li class="ledger-row">
          <div class="ledger-head">
            <div class="hstack wrap">
              <h3 class="title-card ledger-name">
                <a class="link-quiet" href={pageHref(row)}>{row.name}</a>
              </h3>
              {#if row.default}<Badge size="sm" variant="info">Default</Badge>{/if}
              {@render checkBadge(row.name)}
            </div>
            <KebabMenu items={menu(row, index)} ariaLabel="Actions for {row.name}" />
          </div>
          <dl class="kv ledger-facts">
            <dt>File</dt>
            <dd class="mono">{row.file}</dd>
            <dt>Takes</dt>
            <dd>{takesLabel(row)}</dd>
            {#if row.takes !== 'none' && row.default_contra}
              <dt>Default contra</dt>
              <dd><code class="code-chip">{row.default_contra}</code></dd>
            {/if}
            {#if row.takes !== 'none' && routeOf(row)?.books_from}
              <dt>Books from</dt>
              <dd>{routeOf(row)?.books_from}</dd>
            {/if}
            {#if routeOf(row)?.adopts_profile}
              <dt>Adopts</dt>
              <dd>The Monarch profile {routeOf(row)?.adopts_profile}</dd>
            {/if}
            {#if row.takes === 'tagged'}
              <dt>Classifier tags</dt>
              <dd>
                {row.hold_model_routing
                  ? 'Held for review until you accept them'
                  : 'Booked when the classifier adds the tag'}
              </dd>
            {/if}
            {@render usage(row)}
          </dl>
        </li>
      {/each}
    </ul>
    {#if archived.length > 0}
      <div class="archived-group">
        <Disclosure summary="Archived ({archived.length})">
          <ul class="divided-list">
            {#each archived as row (row.name)}
              <li class="ledger-head">
                <div class="vstack archived-name" style:--vstack-gap="0">
                  <span class="title-card">{row.name}</span>
                  <span class="caption mono">{row.file}</span>
                </div>
                <Button variant="secondary" size="sm" onclick={() => unarchive(row)}
                  >Unarchive</Button
                >
              </li>
            {/each}
          </ul>
        </Disclosure>
      </div>
    {/if}
  </LoadState>
</Card>

{#if editing}
  {#key editing.name}
    <LedgerRouteForm
      ledger={editing}
      {routesView}
      {tags}
      onSaved={routeSaved}
      onCancel={() => (editing = null)}
    />
  {/key}
{/if}

{#if adding}
  <FormModal
    bind:open={addOpen}
    title="Add ledger"
    width="440px"
    submitLabel="Add ledger"
    canSubmit={!!newLedger.name.trim()}
    onSubmit={add}
    onCancel={() => (adding = false)}
  >
    <div class="vstack" style:--vstack-gap="var(--space-2)">
      <Field
        label="Name"
        error={addErrors.name}
        description="Lowercase letters, digits, - or _. It becomes the file name and cannot be changed later."
      >
        <Input
          bind:value={newLedger.name}
          monospace
          autocomplete="off"
          placeholder="studio"
          invalid={!!addErrors.name}
        />
      </Field>
      <Field label="Title" optional error={addErrors.title}>
        <Input bind:value={newLedger.title} autocomplete="off" invalid={!!addErrors.title} />
      </Field>
      <Field label="Currency" optional error={addErrors.currency} description="USD when blank.">
        <Input
          bind:value={newLedger.currency}
          monospace
          autocomplete="off"
          placeholder="USD"
          invalid={!!addErrors.currency}
        />
      </Field>
      <Field label="Starting chart" error={addErrors.starter}>
        <Select bind:value={newLedger.starter} options={starterOptions} fullWidth />
      </Field>
      {#if checkErrors.length > 0}
        <Alert appearance="inline" variant="danger">
          <ul class="list-reset">
            {#each checkErrors as line, i (i)}<li class="mono">{line}</li>{/each}
          </ul>
        </Alert>
      {/if}
    </div>
  </FormModal>
{/if}

<ConfirmDialog
  bind:open={confirmArchive.open}
  title="Archive ledger"
  confirmLabel="Archive"
  confirmVariant="danger"
  confirmDisabled={references.length > 0}
  onConfirm={archive}
  onCancel={() => (references = [])}
>
  {#snippet body()}
    {#if references.length > 0}
      <Alert
        appearance="inline"
        variant="warn"
        title="{confirmArchive.target?.name} is still in use"
      >
        <ul class="list-reset">
          {#each references as ref, i (i)}<li>{describeReference(ref)}</li>{/each}
        </ul>
      </Alert>
    {:else}
      <p class="archive-text">
        Are you sure you want to archive the ledger {confirmArchive.target?.name}? Its file stays,
        and it still opens by name, but it leaves the ledger picker and takes nothing from imports
        until you unarchive it.
      </p>
    {/if}
  {/snippet}
</ConfirmDialog>

<style>
  .ledger-row {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }

  .ledger-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .ledger-name {
    margin: 0;
  }

  .ledger-facts {
    font-size: var(--text-sm);
  }

  .archive-text {
    margin: 0;
  }

  .archived-name {
    min-width: 0;
  }

  .archived-group {
    margin-top: var(--space-2);
  }
</style>
