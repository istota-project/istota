<script lang="ts">
  import { onDestroy, onMount, untrack } from 'svelte';
  import { createDrawerClose } from '@minot/ui/ui/drawerClose';
  import { latest } from '@minot/ui/ui/latest';
  import { base } from '$app/paths';
  import { page } from '$app/state';
  import { createUrlSelection } from '$lib/navigation/urlSelection.svelte';
  import { getAccounts, getImportedSummary, type AccountRow } from '$lib/money/api';
  import {
    selectedAccount,
    selectedYear,
    filterText,
    encodeTransactionSelection,
    setTransactionAccounts,
    setTransactionNavigation,
    type TransactionSelection,
  } from '$lib/money/stores/transactions';
  import { selectedLedger } from '$lib/money/stores/ledger';
  import {
    BackLink,
    Button,
    CategoryGroup,
    Chip,
    CountPill,
    Icon,
    ListRow,
    Sidebar,
    SidebarToggle,
    Select,
    Input,
  } from '@minot/ui';
  import { ListChecks, Search, Upload } from '@lucide/svelte';
  import { debounce } from '@minot/ui/ui/debounce';

  let { children } = $props();

  let accounts: AccountRow[] = $state([]);
  let sidebarOpen = $state(false);
  const drawer = createDrawerClose(
    () => sidebarOpen,
    () => (sidebarOpen = false),
  );
  onDestroy(drawer.cancel);
  const handleFilterInput = debounce((value: string) => filterText.set(value), 300);
  onDestroy(() => handleFilterInput.cancel());

  const currentYear = new Date().getFullYear();
  const years = Array.from({ length: 11 }, (_, i) => currentYear - i);

  let selectionReady = $state(false);

  // The import and review pages sit under Transactions but are not the list:
  // they have no accounts, year or filter, and the list's URL selection must
  // not write `?account=` onto their address.
  const onSubpage = $derived(/\/money\/transactions\/(import|review)\/?$/.test(page.url.pathname));

  // The Review button's count: imported rows carrying any review flag. Read
  // again on every move between the list and its subpages, since a review or
  // an import changes it.
  let toReview = $state(0);
  const summaryLoads = latest();
  onDestroy(() => summaryLoads.dispose());
  async function loadSummary() {
    const current = summaryLoads.next();
    try {
      const resp = await getImportedSummary();
      if (current()) toReview = resp.counts.total;
    } catch {
      // The button works without its count.
      if (current()) toReview = 0;
    }
  }
  $effect(() => {
    void page.url.pathname;
    untrack(() => void loadSummary());
  });

  let prevLedger = $state($selectedLedger);

  function applySelection(selection: TransactionSelection) {
    // A subpage's query is its own: Review's `?ledger=` filters the queue and
    // is not the ledger picked for the list.
    if (onSubpage) return;
    if (selection.ledger && selection.ledger !== $selectedLedger) {
      // Ahead of the store, so the ledger change below does not clear the
      // account the same address names.
      prevLedger = selection.ledger;
      selectedLedger.set(selection.ledger);
    }
    selectedAccount.set(selection.account);
    selectedYear.set(selection.year);
  }

  const transactionSel = createUrlSelection<TransactionSelection>({
    key: 'transactions',
    params: ['ledger', 'account', 'year'],
    encode: encodeTransactionSelection,
    decode(params) {
      const year = Number(params.year);
      const validYear = /^\d{4}$/.test(params.year ?? '') && year >= 1900 && year <= 2100;
      return {
        account: params.account ?? '',
        year: params.year === 'all' ? 0 : validYear ? year : currentYear,
        ledger: params.ledger ?? '',
      };
    },
    read: () =>
      selectionReady && !onSubpage
        ? { account: $selectedAccount, year: $selectedYear, ledger: $selectedLedger }
        : null,
    apply: applySelection,
  });

  // A query-only navigation can reuse this layout, including Back after reload.
  let lastUrl = page.url;
  $effect(() => {
    const url = page.url;
    if (url === lastUrl) return;
    lastUrl = url;
    untrack(() => {
      if (!selectionReady) return;
      const selection = transactionSel.current();
      if (selection) applySelection(selection);
    });
  });
  transactionSel.start();
  onMount(() => {
    const selection = transactionSel.current();
    if (selection) applySelection(selection);
    selectionReady = true;
  });

  /** The ledger's accounts by their top-level segment, in ledger order. Each
   *  account keeps the rest of its path as its label, so a third level reads
   *  `AR:Acme` under Assets rather than nesting another indent. */
  const groups = $derived.by(() => {
    const out = new Map<string, { account: string; label: string }[]>();
    for (const row of accounts) {
      const [top, ...rest] = row.account.split(':');
      if (!out.has(top)) out.set(top, []);
      if (rest.length > 0) out.get(top)!.push({ account: row.account, label: rest.join(':') });
    }
    for (const rows of out.values()) rows.sort((a, b) => a.label.localeCompare(b.label));
    return [...out];
  });

  function navigateToAccount(account: string) {
    drawer.run(() =>
      transactionSel.push({ account, year: $selectedYear, ledger: $selectedLedger }),
    );
  }
  setTransactionNavigation(navigateToAccount);
  setTransactionAccounts(() => accounts.map((row) => row.account));

  function selectAccount(fullName: string) {
    navigateToAccount($selectedAccount === fullName ? '' : fullName);
  }

  const accountLoads = latest();
  onDestroy(() => accountLoads.dispose());

  async function loadAccounts(ledger: string) {
    const current = accountLoads.next();
    try {
      const resp = await getAccounts({ ledger: ledger || undefined });
      if (!current()) return;
      accounts = resp.accounts;
    } catch {
      // The page shows its own error; another ledger's accounts must not stay.
      if (current()) accounts = [];
    }
  }

  $effect(() => {
    // Again on the way back from a subpage, since an import can open accounts.
    if (!onSubpage) loadAccounts($selectedLedger);
  });

  $effect(() => {
    const current = $selectedLedger;
    if (current !== prevLedger) {
      prevLedger = current;
      selectedAccount.set('');
    }
  });

  const yearOptions = $derived([
    { value: '', label: 'All' },
    ...($selectedYear && !years.includes($selectedYear) ? [$selectedYear, ...years] : years).map(
      (y) => ({ value: String(y), label: String(y) }),
    ),
  ]);

  const selectedYearValue = $derived($selectedYear ? String($selectedYear) : '');
</script>

{#if onSubpage}
  <div class="money-section-header">
    <BackLink href="{base}/money/transactions" label="Transactions" />
  </div>
  <div class="money-section-body">
    {@render children()}
  </div>
{:else}
  <div class="money-section-header">
    {#if $selectedAccount}
      <Chip
        size="xs"
        removable
        class="active-filter"
        removeLabel="Clear the account filter"
        onremove={() => selectAccount($selectedAccount)}>{$selectedAccount}</Chip
      >
    {/if}
    <div class="money-section-tools control-row">
      <!-- The one placement that isn't a ShellHeader leading slot: the accounts
		     drawer belongs to this sub-route, but the app bar is owned by the money
		     layout above it. Leading position of this toolbar is the closest
		     equivalent — and on mobile the toolbar is already a full-width row, so
		     it costs no extra height either. -->
      <SidebarToggle
        open={sidebarOpen}
        label="Accounts"
        count={accounts.length}
        onclick={() => (sidebarOpen = !sidebarOpen)}
      />
      <Select
        value={selectedYearValue}
        options={yearOptions}
        onValueChange={(v) => selectedYear.set(v === '' ? 0 : Number(v))}
        ariaLabel="Year"
        minChars={4}
      />
      {#snippet searchIcon()}<Icon icon={Search} size="sm" />{/snippet}
      <Input
        type="search"
        size="toolbar"
        clearable
        prefix={searchIcon}
        class="money-control-input"
        aria-label="Filter transactions"
        placeholder="Filter by tag, payee..."
        value={$filterText}
        oninput={(e) => handleFilterInput(e.currentTarget.value)}
      />
      <Button
        size="sm"
        variant="secondary"
        icon={Upload}
        href="{base}/money/transactions/import"
        ariaLabel="Import"><span class="txn-tool-label">Import</span></Button
      >
      <Button
        size="sm"
        variant="secondary"
        icon={ListChecks}
        href="{base}/money/transactions/review"
        ariaLabel={toReview > 0 ? `Review, ${toReview} to review across ledgers` : 'Review'}
        ><span class="txn-tool-label">Review</span>
        <CountPill count={toReview} title="{toReview} to review across ledgers" /></Button
      >
    </div>
  </div>

  <div class="txn-body">
    <Sidebar open={sidebarOpen} onClose={() => (sidebarOpen = false)}>
      {#each groups as [top, rows] (top)}
        <CategoryGroup
          label={top}
          count={rows.length}
          collapsible
          storageKey={`money:section:${top}`}
          active={$selectedAccount === top}
          onSelect={() => selectAccount(top)}
        >
          {#each rows as row (row.account)}
            <ListRow
              density="sm"
              title={row.account}
              active={$selectedAccount === row.account}
              onclick={() => selectAccount(row.account)}
            >
              {row.label}
            </ListRow>
          {/each}
        </CategoryGroup>
      {/each}
    </Sidebar>

    <div class="txn-main">
      {@render children()}
    </div>
  </div>
{/if}

<style>
  /* The chip precedes the toolbar in the DOM because on a wide screen it sits
     at the section's leading edge, with the tools pushed right by their own
     auto margin — one row, reading left to right. Below 768px the header wraps
     and the tools take the full width, so that same DOM order put the chip on
     the line *above* the controls it qualifies: the account filter appeared
     before there was any visible filter bar for it to belong to. Ordering it
     after leaves the toolbar where it always is — the first thing under the
     section nav — and hangs the chip beneath it. `order` rather than moving
     the markup, so the wide layout and the tab order are both untouched. */
  @media (max-width: 768px) {
    .money-section-header :global(.active-filter) {
      order: 1;
    }

    /* Glyph-only below 768px, so the filter keeps its room; each button's
       aria-label carries its name, and Review's count stays. */
    .txn-tool-label {
      display: none;
    }
  }

  .txn-body {
    display: flex;
    flex: 1;
    min-height: 0;
    position: relative;
  }

  .txn-main {
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }
</style>
