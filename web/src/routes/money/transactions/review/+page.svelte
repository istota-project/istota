<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { base } from '$app/paths';
  import { Button, ConfirmDialog, EmptyState, LoadState, Select } from '@minot/ui';
  import { createUrlSelection } from '$lib/navigation/urlSelection.svelte';
  import { latest } from '@minot/ui/ui/latest';
  import { notifyError, notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
  import {
    ApiError,
    acceptImportedTransactions,
    bookImportedInto,
    decideImportedDuplicate,
    getAccounts,
    getCategories,
    getImportAccounts,
    getImportedTransactions,
    getLedgerSettings,
    getLedgers,
    getTags,
    leaveImportedOutOf,
    classifyImportsAgain,
    previewResetImportedTransaction,
    reclassifyImportedTransaction,
    resetImportedTransaction,
    type BookingResult,
    type ResetPreview,
    type Category,
    type DuplicateDecision,
    type ImportAccount,
    type ImportedTransaction,
    type LedgerSettingsRow,
    type Tag,
  } from '$lib/money/api';
  import {
    balanceSheetAccounts,
    householdLedger,
    otherLedgerNames,
    unmappedSourceAccounts,
  } from '$lib/money/importAccounts';
  import { categoryLink, heldLedgers, resetLine } from '$lib/money/review';
  import { taxLedgerTag } from '$lib/money/splits';
  import ClassifyDrawer from '$lib/components/money/ClassifyDrawer.svelte';
  import ReviewList from '$lib/components/money/ReviewList.svelte';
  import RuleFromRow from '$lib/components/money/RuleFromRow.svelte';
  import UnmappedAccountCard from '$lib/components/money/UnmappedAccountCard.svelte';

  /**
   * The review queue for imported transactions: every stored row carrying a
   * review flag, grouped by why. Each action writes at once and the list is
   * read again after it, so a row that is settled leaves the queue.
   */

  const NOTICE = { key: 'money:review' };
  const LIMIT = 500;

  let rows: ImportedTransaction[] = $state([]);
  let total = $state(0);
  let loading = $state(true);
  let loadError = $state('');
  let busy: number[] = $state([]);
  let selected: number[] = $state([]);
  let requeueing = $state(false);

  let categories: Category[] = $state([]);
  let tags: Tag[] = $state([]);
  let ledgers: string[] = $state([]);
  // What "Business share" in the classify dialog tags; null hides it.
  let businessTag: string | null = $state(null);

  // For mapping an account rows wait on; loaded only when some row does.
  let ledgerSettings: LedgerSettingsRow[] = $state([]);
  let importAccounts: ImportAccount[] = $state([]);
  let accountOptions: string[] = $state([]);
  let mappingLoaded = false;

  const unmapped = $derived(unmappedSourceAccounts(rows));
  const categoryKinds = $derived(Object.fromEntries(categories.map((c) => [c.id, c.kind])));

  function categoryHref(row: ImportedTransaction): string | null {
    const link = categoryLink(row, categories, household);
    if (!link) return null;
    const query = new URLSearchParams({
      ledger: link.ledger,
      account: link.account,
      year: String(link.year),
    });
    return `${base}/money/transactions/?${query}`;
  }
  const household = $derived(householdLedger(ledgerSettings));
  const otherLedgers = $derived(otherLedgerNames(ledgerSettings, household));

  // '' for every ledger. A transaction has one classification for all of
  // them, so the queue starts whole; the filter narrows it to the rows booked,
  // held or excluded in one ledger.
  let ledgerFilter = $state('');
  let filterReady = $state(false);
  const ledgerOptions = $derived([
    { value: '', label: 'All ledgers' },
    ...(ledgerFilter && !ledgers.includes(ledgerFilter) ? [ledgerFilter, ...ledgers] : ledgers).map(
      (l) => ({ value: l, label: l }),
    ),
  ]);

  const filterSel = createUrlSelection<{ ledger: string }>({
    key: 'review',
    params: ['ledger'],
    encode: (sel): Record<string, string> => (sel.ledger ? { ledger: sel.ledger } : {}),
    decode: (params) => ({ ledger: params.ledger ?? '' }),
    read: () => (filterReady ? { ledger: ledgerFilter } : null),
    apply: (sel) => {
      if (sel.ledger === ledgerFilter) return;
      ledgerFilter = sel.ledger;
      selected = [];
      void load();
    },
  });
  filterSel.start();

  let classifying: ImportedTransaction | null = $state(null);
  // The row "Always do this" draws a rule from.
  let ruleRow: ImportedTransaction | null = $state(null);

  const loads = latest();
  onDestroy(() => loads.dispose());

  async function load() {
    const current = loads.next();
    try {
      const resp = await getImportedTransactions({
        flag: 'any',
        ledger: ledgerFilter || undefined,
        limit: LIMIT,
      });
      if (!current()) return;
      rows = resp.transactions;
      total = resp.total;
      loadError = '';
      if (!mappingLoaded && unmappedSourceAccounts(rows).length > 0) void loadMapping();
    } catch (e) {
      if (!current()) return;
      loadError = e instanceof Error ? e.message : 'Failed to load the review queue';
    } finally {
      if (current()) loading = false;
    }
  }

  async function loadMapping() {
    mappingLoaded = true;
    const [settingsResp, accountsResp] = await Promise.allSettled([
      getLedgerSettings(),
      getImportAccounts(),
    ]);
    if (settingsResp.status === 'fulfilled') ledgerSettings = settingsResp.value.ledgers;
    if (accountsResp.status === 'fulfilled') importAccounts = accountsResp.value.import_accounts;
    if (!household) return;
    try {
      accountOptions = balanceSheetAccounts((await getAccounts({ ledger: household })).accounts);
    } catch {
      // The picker still takes a typed account name.
      accountOptions = [];
    }
  }

  async function mapped() {
    try {
      importAccounts = (await getImportAccounts()).import_accounts;
    } catch {
      // Replaces offers what it had; the queue is what matters here.
    }
    await load();
  }

  onMount(async () => {
    ledgerFilter = filterSel.current()?.ledger ?? '';
    filterReady = true;
    void load();
    void loadBusinessTag();
    // The classify dialog and the rule editor work without these: no category
    // or tag names to pick from, no ledgers to keep a row out of.
    const [categoryResp, tagResp, ledgerResp] = await Promise.allSettled([
      getCategories(),
      getTags(),
      getLedgers(),
    ]);
    if (categoryResp.status === 'fulfilled') categories = categoryResp.value.categories;
    if (tagResp.status === 'fulfilled') tags = tagResp.value.tags;
    if (ledgerResp.status === 'fulfilled') ledgers = ledgerResp.value;
  });

  async function loadBusinessTag() {
    try {
      businessTag = taxLedgerTag((await getLedgerSettings()).ledgers);
    } catch {
      businessTag = null;
    }
  }

  function warnRefused(booking: BookingResult | null | undefined) {
    const failed = Object.keys(booking?.failed ?? {});
    if (failed.length === 0) return;
    notifyWarning(
      `${failed.join(', ')} refused the change; it is saved here and written again on the next retry.`,
      { key: 'money:review-refused' },
    );
  }

  async function run(ids: number[], work: () => Promise<BookingResult | null>, done: string) {
    busy = [...busy, ...ids];
    try {
      warnRefused(await work());
      notifySuccess(done, NOTICE);
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'The change failed', NOTICE);
    } finally {
      busy = busy.filter((id) => !ids.includes(id));
    }
    await load();
  }

  /**
   * Accept books a held row where its line says it goes: accept releases
   * only the classifier's hold, so the rows held for another reason are
   * booked into those ledgers first, then everything is accepted.
   */
  function accept(ids: number[]) {
    if (ids.length === 0) return;
    const [first] = ids;
    const n = ids.length;
    const holds = heldLedgers(
      rows.filter((r) => ids.includes(r.id)),
      'beyond_accept',
    );
    void run(
      ids,
      async () => {
        for (const held of holds) {
          const [one, ...rest] = held.ids;
          const booked = await bookImportedInto(
            one,
            held.ledger,
            rest.length > 0 ? rest : undefined,
          );
          warnRefused(booked.booking);
        }
        return (await acceptImportedTransactions(first, n > 1 ? ids : undefined)).booking;
      },
      `Accepted ${n} ${n === 1 ? 'transaction' : 'transactions'}`,
    );
    selected = [];
  }

  const DECIDED: Record<DuplicateDecision, string> = {
    book: 'Booked it',
    discard: 'Discarded it; a later export will not bring it back',
    replace: 'Booked the new one and removed the old',
  };

  function decide(row: ImportedTransaction, decision: DuplicateDecision) {
    void run(
      [row.id],
      async () => (await decideImportedDuplicate(row.id, decision)).booking,
      DECIDED[decision],
    );
  }

  function plural(n: number): string {
    return `${n} ${n === 1 ? 'transaction' : 'transactions'}`;
  }

  function leaveOut(ids: number[], ledger: string) {
    if (ids.length === 0) return;
    const [first, ...rest] = ids;
    void run(
      ids,
      async () =>
        (await leaveImportedOutOf(first, ledger, rest.length > 0 ? rest : undefined)).booking,
      `Left ${plural(ids.length)} out of ${ledger}`,
    );
    selected = selected.filter((id) => !ids.includes(id));
  }

  function remove(row: ImportedTransaction) {
    void run(
      [row.id],
      async () => (await reclassifyImportedTransaction(row.id, { skip: true })).booking,
      'Removed it from every ledger',
    );
  }

  // Reset the ledger entry asks first, with what it would write per ledger:
  // it books from the row's classification, which may not be the edit's.
  let resetting: { row: ImportedTransaction; preview: ResetPreview } | null = $state(null);
  let resetOpen = $state(false);

  async function reset(row: ImportedTransaction, to: 'ledger' | 'rules') {
    if (to === 'rules') {
      void run(
        [row.id],
        async () => (await resetImportedTransaction(row.id, to)).booking,
        'Classified it by the rules again',
      );
      return;
    }
    busy = [...busy, row.id];
    try {
      resetting = { row, preview: await previewResetImportedTransaction(row.id) };
      resetOpen = true;
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Could not read the ledger entry', NOTICE);
    } finally {
      busy = busy.filter((id) => id !== row.id);
    }
  }

  function confirmReset() {
    if (!resetting) return;
    const { row } = resetting;
    void run(
      [row.id],
      async () => (await resetImportedTransaction(row.id, 'ledger')).booking,
      'Rewrote the ledger entry',
    );
  }

  async function classified() {
    classifying = null;
    notifySuccess('Saved the classification', NOTICE);
    await load();
  }

  function classifiedForRule(row: ImportedTransaction, saved: boolean) {
    openRule(row);
    if (!saved) return;
    notifySuccess('Saved the classification', NOTICE);
    void load();
  }

  function openRule(row: ImportedTransaction) {
    classifying = null;
    ruleRow = row;
  }

  async function ruleDone(applied: boolean) {
    ruleRow = null;
    if (applied) await load();
  }

  async function classifyAgain() {
    requeueing = true;
    try {
      const resp = await classifyImportsAgain();
      if (resp.requeued === 0) {
        notifySuccess('No failed or uncategorized transactions to classify', NOTICE);
      } else {
        notifySuccess(
          `Sent ${resp.requeued} ${resp.requeued === 1 ? 'transaction' : 'transactions'} to the classifier again`,
          NOTICE,
        );
      }
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        notifyWarning(e.message, NOTICE);
      } else {
        notifyError(e instanceof Error ? e.message : 'Could not send them again', NOTICE);
      }
    } finally {
      requeueing = false;
    }
  }
</script>

<div class="review-frame">
  <LoadState
    {loading}
    error={loadError}
    hasData={rows.length > 0}
    empty={rows.length === 0}
    onRetry={load}
  >
    {#snippet header()}
      <div class="toolbar control-row review-bar">
        <span class="caption num">
          {#if total > rows.length}
            The first {rows.length} of {total} to review
          {:else}
            {total} to review
          {/if}
        </span>
        <div class="control-row">
          <Select
            value={ledgerFilter}
            options={ledgerOptions}
            onValueChange={(v) => filterSel.push({ ledger: v })}
            ariaLabel="Ledger"
          />
          <Button size="sm" variant="secondary" onclick={classifyAgain} loading={requeueing}
            >Classify again</Button
          >
        </div>
      </div>
    {/snippet}
    {#snippet emptyState()}
      {#if ledgerFilter}
        <EmptyState actionLabel="Show all ledgers" onaction={() => filterSel.push({ ledger: '' })}>
          Nothing to review in {ledgerFilter}.
        </EmptyState>
      {:else}
        <EmptyState actionLabel="Import a file" actionHref="{base}/money/transactions/import">
          Nothing to review. Imported transactions that need a decision show here.
        </EmptyState>
      {/if}
    {/snippet}
    <ReviewList
      {rows}
      {busy}
      {categoryKinds}
      {categoryHref}
      {tags}
      bind:selected
      onAccept={accept}
      onChange={(row) => (classifying = row)}
      onRule={openRule}
      onDuplicate={decide}
      onReset={reset}
      onLeaveOut={leaveOut}
      onRemove={remove}
    >
      {#snippet groupExtra(group)}
        {#if group.key === 'unmapped_account'}
          <div class="vstack unmapped">
            {#each unmapped as account (`${account.source}:${account.source_account}`)}
              <UnmappedAccountCard
                {account}
                source={account.source}
                name={account.name}
                {household}
                {otherLedgers}
                {accountOptions}
                {importAccounts}
                onMapped={mapped}
              />
            {/each}
          </div>
        {/if}
      {/snippet}
    </ReviewList>
  </LoadState>
</div>

{#if classifying}
  <ClassifyDrawer
    transaction={classifying}
    {categories}
    {tags}
    {ledgers}
    {businessTag}
    onSaved={classified}
    onCancel={() => (classifying = null)}
    onCategoryCreated={(c) => (categories = [...categories, c])}
    onBooked={() => void load()}
    onMakeRule={classifiedForRule}
  />
{/if}

{#if ruleRow}
  <RuleFromRow
    transaction={ruleRow}
    {categories}
    {tags}
    {ledgers}
    onDone={ruleDone}
    onCategoryCreated={(c) => (categories = [...categories, c])}
  />
{/if}

<ConfirmDialog
  bind:open={resetOpen}
  title="Reset the ledger entry"
  confirmLabel="Reset"
  confirmVariant="danger"
  confirmDisabled={!!resetting?.preview.blocked}
  onConfirm={confirmReset}
  onCancel={() => (resetting = null)}
  width="40rem"
>
  {#snippet body()}
    {#if resetting}
      <div class="vstack reset-body">
        <p>
          Reset discards the hand edit and books {resetting.row.payee || resetting.row.description} again
          from its category and tags.
        </p>
        {#if resetting.preview.blocked === 'possible_duplicate'}
          <p>Decide whether it is a duplicate first; Reset changes nothing until then.</p>
        {:else if resetting.preview.blocked === 'unmapped_account'}
          <p>Map its account first; Reset changes nothing until then.</p>
        {:else if resetting.preview.blocked === 'undoing'}
          <p>Its import is being undone, so Reset changes nothing.</p>
        {/if}
        {#each resetting.preview.ledgers as item (item.ledger)}
          <div class="vstack reset-ledger">
            <p>{resetLine(item)}</p>
            {#if item.entry}<pre class="reset-entry">{item.entry}</pre>{/if}
          </div>
        {/each}
      </div>
    {/if}
  {/snippet}
</ConfirmDialog>

<style>
  .review-frame {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    width: min(1100px, 100%);
    margin-inline: auto;
    padding: var(--space-4) var(--space-3);
  }

  .review-bar {
    justify-content: space-between;
  }

  .unmapped {
    --vstack-gap: var(--space-2);
  }

  /* On a phone the mapping form has no border of its own; a rule parts it
     from the account's rows. */
  @media (max-width: 640px) {
    .unmapped {
      padding-bottom: var(--space-3);
      border-bottom: 1px solid var(--border-subtle);
    }
  }

  .reset-body {
    --vstack-gap: var(--space-3);
  }

  .reset-ledger {
    --vstack-gap: var(--space-1);
  }

  .reset-body p {
    margin: 0;
  }

  .reset-entry {
    margin: 0;
    padding: var(--space-2);
    overflow-x: auto;
    font-family: var(--font-mono);
    font-size: var(--text-xs);
    background: var(--surface-base);
    border-radius: var(--radius-sm);
  }
</style>
