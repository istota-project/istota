<script lang="ts">
  import { onDestroy } from 'svelte';
  import { LoadState, Disclosure, SignedValue } from '@minot/ui';
  import { latest } from '@minot/ui/ui/latest';
  import { signedDirection } from '@minot/ui/ui/signed';
  import { goto } from '$app/navigation';
  import StatementToolbar from '$lib/components/money/StatementToolbar.svelte';
  import StatementTree from '$lib/components/money/StatementTree.svelte';
  import StatementFootnote from '$lib/components/money/StatementFootnote.svelte';
  import { getAccounts, type AccountRow } from '$lib/money/api';
  import { selectedLedger } from '$lib/money/stores/ledger';
  import { selectedYear, transactionsUrl } from '$lib/money/stores/transactions';
  import { accountFilter, showEmptyAccounts } from '$lib/money/stores/accounts';
  import { parseAmount, sumConverted, unconvertedLines } from '$lib/money/utils/accounts';

  function navigateToAccount(fullName: string) {
    goto(transactionsUrl(fullName, $selectedYear));
  }

  let loading = $state(true);
  let error = $state('');
  let incomeRows: AccountRow[] = $state([]);
  let expenseRows: AccountRow[] = $state([]);
  let incomeOpen = $state(true);
  let expenseOpen = $state(true);
  /** Set when the ledger holds another currency and the answer carries figures in its own. */
  let conversion: { currency: string; rateDate: string } | null = $state(null);

  let totals = $derived.by(() => {
    if (conversion) {
      const income = -sumConverted(incomeRows);
      const expenses = sumConverted(expenseRows);
      return { income, expenses, net: income - expenses, currency: conversion.currency };
    }
    let income = 0;
    let expenses = 0;
    let currency = '';
    for (const row of incomeRows) {
      const amt = parseAmount(row['sum(position)'] || '');
      if (!isNaN(amt)) income += Math.abs(amt);
      if (!currency) {
        const m = (row['sum(position)'] || '').match(/[A-Z]{2,}/);
        if (m) currency = m[0];
      }
    }
    for (const row of expenseRows) {
      const amt = parseAmount(row['sum(position)'] || '');
      if (!isNaN(amt)) expenses += Math.abs(amt);
      if (!currency) {
        const m = (row['sum(position)'] || '').match(/[A-Z]{2,}/);
        if (m) currency = m[0];
      }
    }
    return { income, expenses, net: income - expenses, currency };
  });

  const loads = latest();
  onDestroy(() => loads.dispose());

  async function loadReport() {
    const current = loads.next();
    loading = true;
    error = '';
    try {
      // With a year, income and expenses are that year's totals; every open
      // account is listed, so the empty ones can be shown.
      const resp = await getAccounts({
        ledger: $selectedLedger || undefined,
        year: $selectedYear || undefined,
      });
      if (!current()) return;
      incomeRows = resp.accounts.filter((r) => r.account.startsWith('Income:'));
      expenseRows = resp.accounts.filter((r) => r.account.startsWith('Expenses:'));
      conversion =
        resp.rate_date && resp.operating_currency
          ? { currency: resp.operating_currency, rateDate: resp.rate_date }
          : null;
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

    <Disclosure variant="section" summary="Income" bind:open={incomeOpen}>
      {#snippet trailing()}<span class="section-total"
          ><SignedValue
            value={totals.income}
            signed={false}
            suffix=" {totals.currency}"
            direction="positive"
          /></span
        >{/snippet}
      <StatementTree
        rows={incomeRows}
        filter={$accountFilter}
        showEmpty={$showEmptyAccounts}
        onSelect={navigateToAccount}
        currency={conversion?.currency}
      />
    </Disclosure>

    <Disclosure variant="section" summary="Expenses" bind:open={expenseOpen}>
      {#snippet trailing()}<span class="section-total"
          ><SignedValue
            value={totals.expenses}
            signed={false}
            suffix=" {totals.currency}"
            direction="negative"
          /></span
        >{/snippet}
      <StatementTree
        rows={expenseRows}
        filter={$accountFilter}
        showEmpty={$showEmptyAccounts}
        onSelect={navigateToAccount}
        currency={conversion?.currency}
      />
    </Disclosure>

    <div class="net-row">
      <span class="net-label">Net income</span>
      <!-- A net of zero is break-even, on the income side. -->
      <span class="net-amount">
        <SignedValue
          value={totals.net}
          signed={false}
          suffix=" {totals.currency}"
          direction={signedDirection(totals.net) === 'negative' ? 'negative' : 'positive'}
        />
      </span>
    </div>

    {#if conversion}
      <StatementFootnote
        currency={conversion.currency}
        rateDate={conversion.rateDate}
        unconverted={unconvertedLines([...incomeRows, ...expenseRows])}
      />
    {/if}
  </div>
</LoadState>

<style>
  .section-total {
    margin-left: auto;
    font-weight: var(--weight-semibold);
    font-variant-numeric: tabular-nums;
    font-size: var(--text-base);
  }

  .net-row {
    display: flex;
    align-items: baseline;
    padding: var(--space-4) var(--space-3) var(--space-2);
    border-top: 2px solid var(--border-default);
    margin-top: var(--space-3);
  }

  .net-label {
    font-weight: var(--weight-semibold);
    font-size: var(--text-base);
  }

  .net-amount {
    margin-left: auto;
    font-weight: var(--weight-semibold);
    font-size: var(--text-base);
    font-variant-numeric: tabular-nums;
  }
</style>
