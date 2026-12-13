<script lang="ts">
  import { onDestroy } from 'svelte';
  import { LoadState, Disclosure, SignedValue } from '@minot/ui';
  import { latest } from '@minot/ui/ui/latest';
  import { signedDirection } from '@minot/ui/ui/signed';
  import { goto } from '$app/navigation';
  import StatementToolbar from '$lib/components/money/StatementToolbar.svelte';
  import StatementTree from '$lib/components/money/StatementTree.svelte';
  import { getAccounts, type AccountRow } from '$lib/money/api';
  import { selectedLedger } from '$lib/money/stores/ledger';
  import { selectedYear, transactionsUrl } from '$lib/money/stores/transactions';
  import { accountFilter, showEmptyAccounts } from '$lib/money/stores/accounts';
  import { parseAmount, formatAmount } from '$lib/money/utils/accounts';

  function navigateToAccount(fullName: string) {
    goto(transactionsUrl(fullName, $selectedYear));
  }

  let loading = $state(true);
  let error = $state('');
  let assetRows: AccountRow[] = $state([]);
  let liabilityRows: AccountRow[] = $state([]);
  let equityRows: AccountRow[] = $state([]);
  let assetsOpen = $state(true);
  let liabilitiesOpen = $state(true);
  let equityOpen = $state(true);

  let totals = $derived.by(() => {
    let assetsRaw = 0;
    let liabilitiesRaw = 0;
    let equityRaw = 0;
    let currency = '';

    function extractCurrency(pos: string) {
      if (!currency) {
        const m = pos.match(/[A-Z]{2,}/);
        if (m) currency = m[0];
      }
    }

    for (const row of assetRows) {
      const amt = parseAmount(row['sum(position)'] || '');
      if (!isNaN(amt)) assetsRaw += amt;
      extractCurrency(row['sum(position)'] || '');
    }
    for (const row of liabilityRows) {
      const amt = parseAmount(row['sum(position)'] || '');
      if (!isNaN(amt)) liabilitiesRaw += amt;
      extractCurrency(row['sum(position)'] || '');
    }
    for (const row of equityRows) {
      const amt = parseAmount(row['sum(position)'] || '');
      if (!isNaN(amt)) equityRaw += amt;
      extractCurrency(row['sum(position)'] || '');
    }
    // Assets are positive in beancount. Liabilities/equity are negative (credit accounts).
    // Display liabilities/equity as positive numbers (negate the raw sum).
    // Net worth = assets + liabilities (raw), since liabilities raw is negative.
    return {
      assets: assetsRaw,
      liabilities: -liabilitiesRaw,
      equity: -equityRaw,
      netWorth: assetsRaw + liabilitiesRaw,
      currency,
    };
  });

  const loads = latest();
  onDestroy(() => loads.dispose());

  async function loadReport() {
    const current = loads.next();
    loading = true;
    error = '';
    try {
      // With a year, these accounts are their balance at its end (at today
      // for the current year).
      const resp = await getAccounts({
        ledger: $selectedLedger || undefined,
        year: $selectedYear || undefined,
      });
      if (!current()) return;
      assetRows = resp.accounts.filter((r) => r.account.startsWith('Assets:'));
      liabilityRows = resp.accounts.filter((r) => r.account.startsWith('Liabilities:'));
      equityRows = resp.accounts.filter((r) => r.account.startsWith('Equity:'));
    } catch (e) {
      if (!current()) return;
      if (e instanceof Error) error = e.message;
      else error = 'Failed to load report';
    } finally {
      if (current()) loading = false;
    }
  }

  $effect(() => {
    $selectedLedger;
    $selectedYear;
    loadReport();
  });
</script>

<LoadState {loading} {error}>
  <div class="report-content">
    <StatementToolbar />

    <div class="net-worth-banner">
      <span class="nw-label">Net worth</span>
      <!-- A net worth of zero is on the positive side. -->
      <span class="nw-amount">
        <SignedValue
          value={totals.netWorth}
          signed={false}
          suffix=" {totals.currency}"
          direction={signedDirection(totals.netWorth) === 'negative' ? 'negative' : 'positive'}
        />
      </span>
    </div>

    <Disclosure variant="section" summary="Assets" bind:open={assetsOpen}>
      {#snippet trailing()}<span class="section-total"
          >{formatAmount(totals.assets, totals.currency)}</span
        >{/snippet}
      <StatementTree
        rows={assetRows}
        filter={$accountFilter}
        showEmpty={$showEmptyAccounts}
        onSelect={navigateToAccount}
      />
    </Disclosure>

    <Disclosure variant="section" summary="Liabilities" bind:open={liabilitiesOpen}>
      {#snippet trailing()}<span class="section-total"
          >{formatAmount(totals.liabilities, totals.currency)}</span
        >{/snippet}
      <StatementTree
        rows={liabilityRows}
        filter={$accountFilter}
        showEmpty={$showEmptyAccounts}
        onSelect={navigateToAccount}
      />
    </Disclosure>

    <Disclosure variant="section" summary="Equity" bind:open={equityOpen}>
      {#snippet trailing()}<span class="section-total"
          >{formatAmount(totals.equity, totals.currency)}</span
        >{/snippet}
      <StatementTree
        rows={equityRows}
        filter={$accountFilter}
        showEmpty={$showEmptyAccounts}
        onSelect={navigateToAccount}
      />
    </Disclosure>
  </div>
</LoadState>

<style>
  .net-worth-banner {
    display: flex;
    align-items: baseline;
    padding: var(--space-4) var(--space-3);
    margin-bottom: var(--space-2);
    background: var(--surface-card);
    border-radius: var(--radius-card);
  }

  .nw-label {
    font-weight: var(--weight-semibold);
    font-size: var(--text-lg);
  }

  .nw-amount {
    margin-left: auto;
    font-weight: var(--weight-semibold);
    font-size: var(--text-lg);
    font-variant-numeric: tabular-nums;
  }

  .section-total {
    margin-left: auto;
    font-weight: var(--weight-semibold);
    font-variant-numeric: tabular-nums;
    font-size: var(--text-base);
    color: var(--text-primary);
  }
</style>
