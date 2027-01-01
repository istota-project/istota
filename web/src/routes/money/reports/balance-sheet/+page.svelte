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
  import { selectedReportYear, transactionsUrl } from '$lib/money/stores/transactions';
  import { accountFilter, showEmptyAccounts } from '$lib/money/stores/accounts';
  import {
    formatAmount,
    formatDecimal,
    sumConverted,
    unconvertedLines,
    withFigures,
  } from '$lib/money/utils/accounts';

  function navigateToAccount(fullName: string) {
    goto(transactionsUrl(fullName, $selectedReportYear));
  }

  let loading = $state(true);
  let error = $state('');
  let assetRows: AccountRow[] = $state([]);
  let liabilityRows: AccountRow[] = $state([]);
  let equityRows: AccountRow[] = $state([]);
  let assetsOpen = $state(true);
  let liabilitiesOpen = $state(true);
  let equityOpen = $state(true);
  let currency = $state('');
  /** Set when the ledger holds anything besides its currency and the answer carries figures in it. */
  let conversion: {
    rateDate: string;
    /** Ledger sign: a gain is negative, like any equity credit. Absent with no second currency. */
    translation?: number | null;
    unavailable: string[];
  } | null = $state(null);

  // Liabilities and equity are negative in the ledger and shown positive.
  let totals = $derived.by(() => {
    const assets = sumConverted(assetRows);
    const liabilities = sumConverted(liabilityRows);
    const equity = sumConverted(equityRows) + (conversion?.translation ?? 0);
    return {
      assets,
      liabilities: -liabilities,
      equity: -equity,
      netWorth: assets + liabilities,
    };
  });
  let unconverted = $derived(unconvertedLines([...assetRows, ...liabilityRows, ...equityRows]));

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
        year: $selectedReportYear || undefined,
      });
      if (!current()) return;
      const figures = withFigures(
        resp.accounts.filter((r) => /^(Assets|Liabilities|Equity):/.test(r.account)),
        resp.operating_currency,
      );
      assetRows = figures.rows.filter((r) => r.account.startsWith('Assets:'));
      liabilityRows = figures.rows.filter((r) => r.account.startsWith('Liabilities:'));
      equityRows = figures.rows.filter((r) => r.account.startsWith('Equity:'));
      currency = figures.currency;
      conversion =
        figures.fromServer && resp.rate_date
          ? {
              rateDate: resp.rate_date,
              translation: resp.translation == null ? resp.translation : Number(resp.translation),
              unavailable: resp.translation_unavailable ?? [],
            }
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
    $selectedReportYear;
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
          suffix=" {currency}"
          direction={signedDirection(totals.netWorth) === 'negative' ? 'negative' : 'positive'}
        />
      </span>
    </div>

    <Disclosure variant="section" summary="Assets" bind:open={assetsOpen}>
      {#snippet trailing()}<span class="section-total">{formatAmount(totals.assets, currency)}</span
        >{/snippet}
      <StatementTree
        rows={assetRows}
        filter={$accountFilter}
        showEmpty={$showEmptyAccounts}
        onSelect={navigateToAccount}
        currency={conversion ? currency : undefined}
      />
    </Disclosure>

    <Disclosure variant="section" summary="Liabilities" bind:open={liabilitiesOpen}>
      {#snippet trailing()}<span class="section-total"
          >{formatAmount(totals.liabilities, currency)}</span
        >{/snippet}
      <StatementTree
        rows={liabilityRows}
        filter={$accountFilter}
        showEmpty={$showEmptyAccounts}
        onSelect={navigateToAccount}
        currency={conversion ? currency : undefined}
      />
    </Disclosure>

    <Disclosure variant="section" summary="Equity" bind:open={equityOpen}>
      {#snippet trailing()}<span class="section-total">{formatAmount(totals.equity, currency)}</span
        >{/snippet}
      <StatementTree
        rows={equityRows}
        filter={$accountFilter}
        showEmpty={$showEmptyAccounts}
        onSelect={navigateToAccount}
        currency={conversion ? currency : undefined}
      >
        {#snippet after()}
          {#if conversion && conversion.translation !== undefined}
            <div class="record-row record-row--tree translation-row">
              <span class="translation-name">Currency translation (unrealized)</span>
              <span class="translation-value num">
                {#if conversion.translation != null}
                  {formatDecimal(-conversion.translation)}
                {:else}
                  <span title="No rate or cost for {conversion.unavailable.join(', ')}"
                    >Unavailable</span
                  >
                {/if}
              </span>
            </div>
          {/if}
        {/snippet}
      </StatementTree>
    </Disclosure>

    {#if conversion || unconverted.length > 0}
      <StatementFootnote
        {currency}
        rateDate={conversion?.rateDate}
        {unconverted}
        converted={conversion != null}
        balances
      />
      {#if conversion && conversion.translation == null && conversion.unavailable.length > 0}
        <p class="translation-note caption">
          The currency translation needs a rate or a cost for {conversion.unavailable.join(', ')}.
        </p>
      {/if}
    {/if}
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

  /* Lines up with StatementTree's account rows: the toggle's width, then the "In" column. */
  .translation-row {
    padding-left: calc(0.75rem + var(--icon-xs) + var(--space-1));
  }

  .translation-name {
    flex: 1;
    font-style: italic;
  }

  .translation-value {
    width: 9rem;
  }

  .translation-note {
    padding: 0 var(--space-3);
    margin: 0;
  }
</style>
