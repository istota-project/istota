<script lang="ts">
  import { onDestroy } from 'svelte';
  import { base } from '$app/paths';
  import { latest } from '@minot/ui/ui/latest';
  import {
    getTransactions,
    getPostings,
    getCategories,
    getImportedTransaction,
    getLedgerSettings,
    getLedgers,
    getTags,
    updateTransaction,
    type Category,
    type ImportedTransaction,
    type Tag,
    type TransactionRow,
    type PostingRow,
  } from '$lib/money/api';
  import {
    selectedAccount,
    selectedYear,
    filterText,
    getTransactionAccounts,
    getTransactionNavigation,
  } from '$lib/money/stores/transactions';
  import { selectedLedger } from '$lib/money/stores/ledger';
  import { accountDirection, displayBalance } from '$lib/money/utils/accounts';
  import { signedColor } from '@minot/ui/ui/signed';
  import {
    Badge,
    EmptyState,
    KebabMenu,
    LoadState,
    Pagination,
    Timestamp,
    type KebabItem,
  } from '@minot/ui';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import { tagColor } from '$lib/money/categories';
  import { taxLedgerTag } from '$lib/money/splits';
  import ClassifyDrawer from '$lib/components/money/ClassifyDrawer.svelte';
  import RuleFromRow from '$lib/components/money/RuleFromRow.svelte';
  import TransactionForm from '$lib/components/money/TransactionForm.svelte';
  import PaymentLinkDialog from '$lib/components/money/PaymentLinkDialog.svelte';

  const navigateToAccount = getTransactionNavigation();
  const accountNames = getTransactionAccounts();

  // The list stays mounted, faded, through a reload, so it would keep its offset.
  let scroller: HTMLElement | undefined = $state();
  $effect(() => {
    void $selectedAccount;
    void $selectedYear;
    void currentPage;
    if (scroller) scroller.scrollTop = 0;
  });

  let transactions: TransactionRow[] = $state([]);
  let loading = $state(true);
  let error = $state('');
  let total = $state(0);
  let transfersHidden = $state(false);
  let currentPage = $state(1);
  let perPage = 100;

  // Edit-transaction modal state.
  let editingTxn: TransactionRow | null = $state(null);

  function openEdit(txn: TransactionRow) {
    editingTxn = txn;
  }

  async function handleEditSave(data: {
    payee: string;
    narration: string;
    date: string;
    account: string;
    position: string;
  }) {
    if (!editingTxn) return;
    const original = editingTxn;
    if (!original.id) {
      throw new Error('This transaction has no stable id yet — run the id backfill first.');
    }
    await updateTransaction({
      ledger: $selectedLedger || undefined,
      id: original.id,
      old_account: original.account,
      old_position: original.position,
      new_payee: data.payee,
      new_narration: data.narration,
      new_date: data.date,
      new_account: data.account,
      new_position: data.position,
    });
    editingTxn = null;
    await load(currentOpts(currentPage));
  }

  // "Classify…" on an entry booked from an imported transaction: the stored
  // row, and what the dialog picks from, read when it is first opened.
  let classifying: ImportedTransaction | null = $state(null);
  let pickLists: {
    categories: Category[];
    tags: Tag[];
    ledgers: string[];
    businessTag: string | null;
  } | null = $state(null);

  // The configured tags, read once for the badges' colours; without them every badge is grey.
  let tagList: Tag[] = $state([]);
  getTags()
    .then((resp) => (tagList = resp.tags))
    .catch(() => {});

  async function openClassify(importedId: number) {
    try {
      const [resp, lists] = await Promise.all([
        getImportedTransaction(importedId),
        pickLists ?? loadPickLists(),
      ]);
      pickLists = lists;
      classifying = resp.transaction;
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Could not open the transaction', {
        key: 'money:classify',
      });
    }
  }

  async function loadPickLists() {
    const [categoryResp, tagResp, ledgers] = await Promise.all([
      getCategories(),
      getTags(),
      getLedgers(),
    ]);
    return {
      categories: categoryResp.categories,
      tags: tagResp.tags,
      ledgers,
      businessTag: await loadBusinessTag(),
    };
  }

  // What "Business share" tags; without it the dialog offers Split alone.
  async function loadBusinessTag(): Promise<string | null> {
    try {
      return taxLedgerTag((await getLedgerSettings()).ledgers);
    } catch {
      return null;
    }
  }

  async function classified() {
    classifying = null;
    notifySuccess('Saved the classification', { key: 'money:classify' });
    await load(currentOpts(currentPage));
  }

  // The row "Make a rule…" in the dialog draws a rule from.
  let ruleRow: ImportedTransaction | null = $state(null);

  function classifiedForRule(row: ImportedTransaction, saved: boolean) {
    classifying = null;
    ruleRow = row;
    if (!saved) return;
    notifySuccess('Saved the classification', { key: 'money:classify' });
    void load(currentOpts(currentPage));
  }

  async function ruleDone(applied: boolean) {
    ruleRow = null;
    if (applied) await load(currentOpts(currentPage));
  }

  // The id of the credit whose invoice picker is open.
  let linking: string | null = $state(null);

  async function linked(invoiceNumber: string) {
    linking = null;
    notifySuccess(`Marked ${invoiceNumber} paid`, { key: 'money:invoice-link' });
    await load(currentOpts(currentPage));
  }

  function rowMenu(txn: TransactionRow): KebabItem[] {
    // An imported entry is edited through its classification (payee, category,
    // tags, which route it between ledgers); a hand edit of the entry diverges it.
    const importedId = txn.imported_id;
    const items: KebabItem[] =
      importedId != null
        ? [
            { label: 'Edit transaction', onSelect: () => void openClassify(importedId) },
            { label: 'Edit ledger entry…', onSelect: () => openEdit(txn) },
          ]
        : [{ label: 'Edit transaction', onSelect: () => openEdit(txn) }];
    // An income posting is the side of a payment this page lists.
    const id = txn.id;
    if (id && !txn.paid_invoice && txn.account.startsWith('Income:')) {
      items.push({ label: 'Mark as payment for…', onSelect: () => (linking = id) });
    }
    return items;
  }

  // Track expanded transactions and their postings
  let expandedKeys = $state(new Set<string>());
  let postingsCache = $state(new Map<string, PostingRow[]>());
  let postingsLoading = $state(new Set<string>());

  function txnKey(txn: TransactionRow): string {
    return `${txn.date}|${txn.payee}|${txn.narration}|${txn.account}|${txn.position}`;
  }

  async function toggleExpand(txn: TransactionRow) {
    const key = txnKey(txn);
    if (expandedKeys.has(key)) {
      const next = new Set(expandedKeys);
      next.delete(key);
      expandedKeys = next;
      return;
    }

    // Expand and fetch postings if not cached
    const nextExpanded = new Set(expandedKeys);
    nextExpanded.add(key);
    expandedKeys = nextExpanded;

    if (!postingsCache.has(key)) {
      // A reload clears the cache, and keys carry no ledger, so an answer for
      // the list that was replaced must not land in the new one.
      const current = loads.peek();
      const nextLoading = new Set(postingsLoading);
      nextLoading.add(key);
      postingsLoading = nextLoading;
      try {
        const resp = await getPostings({
          ledger: $selectedLedger || undefined,
          date: txn.date,
          payee: txn.payee,
          narration: txn.narration,
          account: txn.account,
          position: txn.position,
        });
        if (!current()) return;
        const nextCache = new Map(postingsCache);
        nextCache.set(key, resp.postings);
        postingsCache = nextCache;
      } catch {
        // Silently fail — row stays expanded but empty
      } finally {
        if (current()) {
          const nl = new Set(postingsLoading);
          nl.delete(key);
          postingsLoading = nl;
        }
      }
    }
  }

  // An all-years query is slower than one year, so a filter change routinely
  // overtakes the load before it; only the newest answer may land.
  const loads = latest();
  onDestroy(() => loads.dispose());

  async function load(opts: {
    ledger: string;
    account: string;
    year: number;
    filter: string;
    page: number;
  }) {
    const current = loads.next();
    loading = true;
    error = '';
    try {
      const resp = await getTransactions({
        ledger: opts.ledger || undefined,
        exact_account: opts.account || undefined,
        year: opts.year || undefined,
        filter: opts.filter || undefined,
        page: opts.page,
        per_page: perPage,
      });
      if (!current()) return;
      transactions = resp.transactions;
      total = resp.total;
      transfersHidden = resp.transfers_hidden;
      // Clear expand state on reload
      expandedKeys = new Set();
      postingsCache = new Map();
      postingsLoading = new Set();
    } catch (e) {
      if (!current()) return;
      if (e instanceof Error) error = e.message;
      else error = 'Failed to load transactions';
    } finally {
      if (current()) loading = false;
    }
  }

  function currentOpts(page: number) {
    return {
      ledger: $selectedLedger,
      account: $selectedAccount,
      year: $selectedYear,
      filter: $filterText,
      page,
    };
  }

  // Reload and reset to page 1 when any filter changes
  $effect(() => {
    const opts = currentOpts(1);
    currentPage = 1;
    load(opts);
  });

  function goToPage(page: number) {
    if (page < 1 || (page - 1) * perPage >= total) return;
    currentPage = page;
    load(currentOpts(currentPage));
  }

  interface TxnGroup {
    date: string;
    rows: TransactionRow[];
  }

  let grouped = $derived.by(() => {
    const groups: TxnGroup[] = [];
    let lastDate = '';
    for (const txn of transactions) {
      if (txn.date !== lastDate) {
        groups.push({ date: txn.date, rows: [] });
        lastDate = txn.date;
      }
      groups[groups.length - 1].rows.push(txn);
    }
    return groups;
  });

  let totalPages = $derived(Math.max(1, Math.ceil(total / perPage)));

  const GROUP_DATE = { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' } as const;

  function shortAccount(account: string): string {
    const parts = account.split(':');
    if (parts.length <= 2) return account;
    return parts.slice(-2).join(':');
  }
</script>

<div class="txn-content">
  <!-- A page change keeps the rows on screen, faded, under the bar. -->
  <LoadState
    loading={loading && transactions.length === 0}
    {error}
    empty={transactions.length === 0}
  >
    {#snippet header()}
      <div class="money-toolbar toolbar toolbar--bar control-row">
        <span class="caption num">{total.toLocaleString()} entries</span>
      </div>
    {/snippet}
    {#snippet emptyState()}
      <EmptyState>
        No transactions found.
        {#if transfersHidden && $selectedLedger}
          <br />
          Transfers between accounts are hidden. Show them in
          <a
            class="settings-link"
            href="{base}/money/settings/ledgers/ledger?name={encodeURIComponent($selectedLedger)}"
            >{$selectedLedger}'s settings</a
          >.
        {/if}
      </EmptyState>
    {/snippet}
    <div class="record-list txn-scroll" class:faded={loading} bind:this={scroller}>
      {#each grouped as group (group.date)}
        <div class="record-group micro-label">
          <Timestamp value={group.date} options={GROUP_DATE} title={false} />
        </div>
        {#each group.rows as txn, i (group.date + '-' + i)}
          {@const key = txnKey(txn)}
          {@const isExpanded = expandedKeys.has(key)}
          <!-- A transfer keeps the ledger's sign: negative is money leaving the account. -->
          {@const direction = txn.transfer ? undefined : accountDirection(txn.account)}
          <div
            class="record-row"
            class:is-expanded={isExpanded}
            role="button"
            tabindex="0"
            aria-expanded={isExpanded}
            onclick={() => toggleExpand(txn)}
            onkeydown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                toggleExpand(txn);
              }
            }}
          >
            <div class="txn-main">
              {#if txn.payee}
                <span class="txn-payee">{txn.payee}</span>
              {/if}
              {#if txn.narration}
                <span class="txn-narration">{txn.narration}</span>
              {/if}
              {#if txn.paid_invoice}
                <span class="txn-narration">Paid {txn.paid_invoice}</span>
              {/if}
              {#each txn.tags ?? [] as tag (tag)}
                <Badge size="sm" variant={tagColor(tagList, tag)} uppercase={false} class="txn-tag"
                  >{tag}</Badge
                >
              {/each}
            </div>
            <button
              class="txn-account button-reset caption"
              onclick={(e) => {
                e.stopPropagation();
                navigateToAccount(txn.account);
              }}
              type="button">{shortAccount(txn.account)}</button
            >
            <span
              class="txn-amount num"
              data-direction={direction}
              style:color={direction && signedColor(direction)}
              >{txn.transfer ? txn.position : displayBalance(txn.position, txn.account)}</span
            >
            <KebabMenu items={rowMenu(txn)} />
          </div>
          {#if isExpanded}
            <div class="record-detail postings">
              {#if postingsLoading.has(key)}
                <div class="record-detail-row">
                  <span class="posting-account caption">Loading...</span>
                </div>
              {:else if postingsCache.has(key)}
                {#each postingsCache.get(key) ?? [] as posting}
                  <div class="record-detail-row">
                    <button
                      class="posting-account button-reset caption"
                      onclick={() => navigateToAccount(posting.account)}
                      type="button">{posting.account}</button
                    >
                    <span class="posting-amount num">{posting.position}</span>
                  </div>
                {/each}
              {/if}
            </div>
          {/if}
        {/each}
      {/each}
    </div>

    {#if totalPages > 1}
      <div class="txn-pages">
        <Pagination page={currentPage} pages={totalPages} onchange={goToPage} />
      </div>
    {/if}
  </LoadState>
</div>

{#if linking}
  <PaymentLinkDialog
    target={{ kind: 'transaction', ledgerTxnId: linking, ledger: $selectedLedger || undefined }}
    onLinked={linked}
    onClose={() => (linking = null)}
  />
{/if}

{#if classifying && pickLists}
  <ClassifyDrawer
    transaction={classifying}
    categories={pickLists.categories}
    tags={pickLists.tags}
    ledgers={pickLists.ledgers}
    businessTag={pickLists.businessTag}
    onSaved={classified}
    onCancel={() => (classifying = null)}
    onCategoryCreated={(c) => {
      if (pickLists) pickLists.categories = [...pickLists.categories, c];
    }}
    onBooked={() => void load(currentOpts(currentPage))}
    onMakeRule={classifiedForRule}
  />
{/if}

{#if ruleRow && pickLists}
  <RuleFromRow
    transaction={ruleRow}
    categories={pickLists.categories}
    tags={pickLists.tags}
    ledgers={pickLists.ledgers}
    onDone={ruleDone}
    onCategoryCreated={(c) => {
      if (pickLists) pickLists.categories = [...pickLists.categories, c];
    }}
  />
{/if}

{#if editingTxn}
  <TransactionForm
    txn={editingTxn}
    accounts={accountNames()}
    onSave={handleEditSave}
    onCancel={() => (editingTxn = null)}
  />
{/if}

<style>
  .settings-link {
    color: var(--accent-blue);
  }

  .txn-content {
    display: flex;
    flex-direction: column;
    flex: 1;
    min-height: 0;
  }

  .txn-scroll {
    transition: opacity var(--transition-fast);
  }

  /* The bottom safe area goes on the page's bottom edge (the money layout's
     insetBottom note): the scroller when it is last, else the pagination bar
     pinned under it, whose controls would otherwise sit on the home indicator. */
  .txn-scroll:last-child {
    padding-bottom: max(var(--space-2), var(--safe-bottom));
  }

  .txn-scroll.faded {
    opacity: 0.5;
  }

  .txn-main {
    flex: 1;
    min-width: 0;
    display: flex;
    align-items: center;
    gap: var(--space-2);
    overflow: hidden;
  }

  /* The narration gives up width first, so the payee and tags stay readable. */
  .txn-main :global(.txn-tag) {
    flex-shrink: 0;
  }

  .txn-payee {
    flex-shrink: 0;
    max-width: 50%;
    font-weight: var(--weight-medium);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .txn-narration {
    color: var(--text-muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .txn-account {
    white-space: nowrap;
    flex-shrink: 0;
  }

  .txn-account:hover {
    color: var(--text-muted);
  }

  .txn-amount {
    min-width: 6rem;
  }

  .postings {
    /* design-lint-allow: under the payee, past the row's 0.75rem edge. */
    --record-detail-indent: 2.5rem;
  }

  .posting-account {
    text-align: left;
  }

  .posting-account:hover {
    color: var(--text-secondary);
  }

  .posting-amount {
    margin-left: auto;
    color: var(--text-secondary);
  }

  /* Pinned under the scrolling rows, ruled off from them. */
  .txn-pages {
    flex-shrink: 0;
    border-top: 1px solid var(--border-subtle);
    padding-bottom: var(--safe-bottom);
  }

  @media (max-width: 640px) {
    .txn-account {
      display: none;
    }
    .txn-amount {
      min-width: 4rem;
    }
  }
</style>
