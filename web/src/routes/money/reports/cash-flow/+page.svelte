<script lang="ts">
  import { goto } from '$app/navigation';
  import {
    Chart,
    BarController,
    BarElement,
    LineController,
    LineElement,
    PointElement,
    CategoryScale,
    LinearScale,
    Tooltip,
    Legend,
  } from 'chart.js';
  import { Card, EmptyState, StatTile, LoadState, Disclosure } from '@minot/ui';
  import { getCashFlow, type CashFlowRow } from '$lib/money/api';
  import { signedColor, signedDirection } from '@minot/ui/ui/signed';
  import { selectedLedger } from '$lib/money/stores/ledger';
  import { selectedReportYear, transactionsUrl } from '$lib/money/stores/transactions';
  import StatementFootnote from '$lib/components/money/StatementFootnote.svelte';
  import { currencySymbol } from '$lib/money/currency';
  import { formatAmount, unconvertedLines, withFigures } from '$lib/money/utils/accounts';
  import { onDestroy, untrack } from 'svelte';
  import { latest } from '@minot/ui/ui/latest';
  import { theme } from '$lib/stores/theme';
  import { chartChrome } from '$lib/chartTheme';

  Chart.register(
    BarController,
    BarElement,
    LineController,
    LineElement,
    PointElement,
    CategoryScale,
    LinearScale,
    Tooltip,
    Legend,
  );

  function navigateToAccount(fullName: string) {
    goto(transactionsUrl(fullName, $selectedReportYear));
  }

  let loading = $state(true);
  let error = $state('');
  let rows: CashFlowRow[] = $state([]);
  let currency = $state('');
  /** The ledger holds another currency, and the answer carries figures in its own. */
  let converted = $state(false);
  let chartCanvas: HTMLCanvasElement | undefined = $state();
  let chart: Chart | undefined;
  let selectedMonthIndex = $state(-1); // -1 = latest month
  let incomeOpen = $state(true);
  let expenseOpen = $state(true);

  interface MonthData {
    label: string;
    year: number;
    month: number;
    income: number;
    expenses: number;
    net: number;
    /** `Account: amount` for each amount left out of the figures. */
    unconverted: string[];
    incomeByAccount: Map<string, number>;
    expenseByAccount: Map<string, number>;
  }

  let months: MonthData[] = $derived.by(() => {
    const map = new Map<string, MonthData>();

    for (const row of rows) {
      const y = parseInt(row.year);
      const m = parseInt(row.month);
      const key = `${y}-${String(m).padStart(2, '0')}`;
      if (!map.has(key)) {
        const monthNames = [
          'Jan',
          'Feb',
          'Mar',
          'Apr',
          'May',
          'Jun',
          'Jul',
          'Aug',
          'Sep',
          'Oct',
          'Nov',
          'Dec',
        ];
        map.set(key, {
          label: `${monthNames[m - 1]} ${y}`,
          year: y,
          month: m,
          income: 0,
          expenses: 0,
          net: 0,
          unconverted: [],
          incomeByAccount: new Map(),
          expenseByAccount: new Map(),
        });
      }

      const md = map.get(key)!;
      md.unconverted.push(...unconvertedLines([row]));
      if (row.converted == null) continue;

      // Signed: a refund larger than the month's spending lowers the expenses.
      const amount = Number(row.converted);
      if (row.account.startsWith('Income:')) {
        md.income -= amount;
        md.incomeByAccount.set(row.account, -amount);
      } else if (row.account.startsWith('Expenses:')) {
        md.expenses += amount;
        md.expenseByAccount.set(row.account, amount);
      }
    }

    const sorted = [...map.entries()].sort(([a], [b]) => a.localeCompare(b));
    return sorted.map(([, md]) => {
      md.net = md.income - md.expenses;
      return md;
    });
  });

  let activeMonth = $derived(
    months.length > 0
      ? months[
          selectedMonthIndex >= 0 && selectedMonthIndex < months.length
            ? selectedMonthIndex
            : months.length - 1
        ]
      : null,
  );

  let otherIncompleteMonths = $derived(
    months.filter((m) => m !== activeMonth && m.unconverted.length > 0).map((m) => m.label),
  );

  let savingsRate = $derived(
    activeMonth && activeMonth.income > 0
      ? Math.round((activeMonth.net / activeMonth.income) * 100)
      : 0,
  );

  let sortedIncome = $derived(
    activeMonth ? [...activeMonth.incomeByAccount.entries()].sort((a, b) => b[1] - a[1]) : [],
  );

  let sortedExpenses = $derived(
    activeMonth ? [...activeMonth.expenseByAccount.entries()].sort((a, b) => b[1] - a[1]) : [],
  );

  function shortAccountName(account: string): string {
    const parts = account.split(':');
    return parts.slice(1).join(':');
  }

  /** The share of the total in brackets; none where a refund leaves it without a meaning. */
  function shareOfTotal(amount: number, total: number): string {
    if (amount < 0 || total <= 0) return '';
    return ` (${((amount / total) * 100).toFixed(1)}%)`;
  }

  const loads = latest();
  onDestroy(() => loads.dispose());

  async function loadReport(ledger: string | undefined, year: number | undefined) {
    const current = loads.next();
    loading = true;
    error = '';
    try {
      const resp = await getCashFlow({ ledger, year });
      if (!current()) return;
      const figures = withFigures(resp.results, resp.operating_currency);
      rows = figures.rows;
      currency = figures.currency;
      converted = figures.fromServer;
      selectedMonthIndex = -1;
    } catch (e) {
      if (!current()) return;
      if (e instanceof Error) error = e.message;
      else error = 'Failed to load report';
    } finally {
      if (current()) loading = false;
    }
  }

  function buildChart() {
    if (!chartCanvas || months.length === 0) return;

    if (chart) chart.destroy();

    const labels = months.map((m) => m.label);
    const incomeData = months.map((m) => m.income);
    const expenseData = months.map((m) => -m.expenses);
    const netData = months.map((m) => m.net);

    const chrome = chartChrome();
    chart = new Chart(chartCanvas, {
      type: 'bar',
      data: {
        labels,
        datasets: [
          {
            type: 'bar',
            label: 'Income',
            data: incomeData,
            /* design-lint-allow-begin: data viz — Chart.js takes a config
               object and never reads the cascade, so it cannot resolve var().
               Chart chrome is themed by $lib/chartTheme; these are series. */
            backgroundColor: 'rgba(74, 219, 192, 0.35)',
            borderColor: 'rgba(74, 219, 192, 0.6)',
            borderWidth: 1,
            borderRadius: 2,
            stack: 'main',
            order: 2,
          },
          {
            type: 'bar',
            label: 'Expenses',
            data: expenseData,
            backgroundColor: 'rgba(212, 106, 181, 0.35)',
            borderColor: 'rgba(212, 106, 181, 0.6)',
            /* design-lint-allow-end */
            borderWidth: 1,
            borderRadius: 2,
            stack: 'main',
            order: 2,
          },
          {
            type: 'line',
            label: 'Net',
            data: netData,
            borderColor: chrome.neutral,
            backgroundColor: 'transparent',
            borderWidth: 2,
            pointRadius: 0,
            pointHoverRadius: 4,
            pointHoverBackgroundColor: chrome.neutral,
            tension: 0.3,
            order: 1,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: {
          mode: 'index',
          intersect: false,
        },
        onClick: (_event, elements) => {
          if (elements.length > 0) {
            selectedMonthIndex = elements[0].index;
          }
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: chrome.tooltipBg,
            borderColor: chrome.tooltipBorder,
            borderWidth: 1,
            titleColor: chrome.tooltipTitle,
            bodyColor: chrome.tooltipBody,
            padding: 10,
            callbacks: {
              label: (ctx) => {
                const val = ctx.parsed.y ?? 0;
                return `${ctx.dataset.label}: ${formatAmount(val, currency)}`;
              },
            },
          },
        },
        scales: {
          x: {
            stacked: true,
            grid: { display: false },
            ticks: {
              color: chrome.tick,
              font: { size: 11 },
            },
            border: { display: false },
          },
          y: {
            grid: {
              color: chrome.grid,
            },
            ticks: {
              color: chrome.tick,
              font: { size: 11 },
              callback: (value) => {
                const num = Number(value);
                const size = Math.abs(num);
                const text = size >= 1000 ? `${(size / 1000).toFixed(0)}K` : `${size}`;
                return `${num < 0 ? '-' : ''}${currencySymbol(currency)}${text}`;
              },
            },
            border: { display: false },
          },
        },
      },
    });
  }

  $effect(() => {
    const ledger = $selectedLedger || undefined;
    const year = $selectedReportYear || undefined;
    untrack(() => loadReport(ledger, year));
  });

  $effect(() => {
    const _m = months;
    const _loading = loading;
    // Chart.js holds its colors as plain config, so a theme flip needs a
    // rebuild — reading $theme here makes this effect depend on it.
    const _theme = $theme;
    if (!_loading && chartCanvas && _m.length > 0) {
      untrack(() => buildChart());
    }
  });
  onDestroy(() => {
    chart?.destroy();
    chart = undefined;
  });
</script>

<LoadState {loading} {error} empty={months.length === 0}>
  {#snippet emptyState()}
    <EmptyState>No data for the selected period.</EmptyState>
  {/snippet}
  <div class="cashflow-page">
    <!-- design-lint-allow: a chart panel -->
    <Card as="div" variant="flat" padding="sm" class="chart-container">
      <canvas bind:this={chartCanvas}></canvas>
    </Card>

    {#if activeMonth}
      <div class="month-title">
        {activeMonth.label}
      </div>

      <div class="summary-cards">
        <StatTile label="Income" surface align="center" valueColor={signedColor('positive')}>
          {formatAmount(activeMonth.income, currency)}
        </StatTile>
        <StatTile label="Expenses" surface align="center" valueColor={signedColor('negative')}>
          {formatAmount(activeMonth.expenses, currency)}
        </StatTile>
        <!-- `>= 0` rather than `> 0`: a net of exactly zero reads as the
             break-even it is, which is the income side of the line here. -->
        <StatTile
          label="Net income"
          surface
          align="center"
          valueColor={signedColor(
            signedDirection(activeMonth.net) === 'negative' ? 'negative' : 'positive',
          )}
        >
          {formatAmount(activeMonth.net, currency)}
        </StatTile>
        <StatTile
          label="Margin"
          surface
          align="center"
          valueColor={signedColor(signedDirection(savingsRate))}
        >
          {savingsRate}%
        </StatTile>
      </div>

      <div class="breakdowns">
        <Disclosure variant="section" summary="Income" bind:open={incomeOpen}>
          <div class="breakdown-list">
            {#each sortedIncome as [account, amount]}
              <div class="record-row record-row--tree">
                <button
                  class="record-name button-reset"
                  type="button"
                  onclick={() => navigateToAccount(account)}
                >
                  {shortAccountName(account)}
                </button>
                <span
                  class="breakdown-amount num"
                  data-direction="positive"
                  style:color={signedColor('positive')}
                >
                  {formatAmount(amount, currency)}{shareOfTotal(amount, activeMonth.income)}
                </span>
              </div>
            {/each}
          </div>
        </Disclosure>

        <Disclosure variant="section" summary="Expenses" bind:open={expenseOpen}>
          <div class="breakdown-list">
            {#each sortedExpenses as [account, amount]}
              <div class="record-row record-row--tree">
                <button
                  class="record-name button-reset"
                  type="button"
                  onclick={() => navigateToAccount(account)}
                >
                  {shortAccountName(account)}
                </button>
                <span
                  class="breakdown-amount num"
                  data-direction="negative"
                  style:color={signedColor('negative')}
                >
                  {formatAmount(amount, currency)}{shareOfTotal(amount, activeMonth.expenses)}
                </span>
              </div>
            {/each}
          </div>
        </Disclosure>
      </div>

      {#if converted || activeMonth.unconverted.length > 0}
        <StatementFootnote {currency} unconverted={activeMonth.unconverted} {converted} />
      {/if}
      {#if otherIncompleteMonths.length > 0}
        <p class="other-months caption">
          Amounts are also left out in {otherIncompleteMonths.join(', ')}.
        </p>
      {/if}
    {/if}
  </div>
</LoadState>

<style>
  /* Block rather than the card's flex column: Chart.js sizes the canvas
     from this box. */
  .cashflow-page :global(.chart-container) {
    display: block;
    height: 280px;
    margin-bottom: var(--space-4);
  }

  .month-title {
    font-size: var(--text-lg);
    font-weight: var(--weight-semibold);
    padding: var(--space-2) var(--space-3);
  }

  /* Block padding only. An inline inset here would sit *inside* the frame's,
     putting the cards a step in from the chart card above them — the whole
     page reads as one column of cards, and the report convention is that a
     card's box sits on the frame edge while only text steps in (the
     section headers below, balance-sheet's net-worth banner). */
  .summary-cards {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: var(--space-3);
    padding-block: var(--space-2);
    margin-bottom: var(--space-3);
  }

  /* `.breakdowns` is a bare grouping element: its section headers carry their
     own inline padding (`Disclosure variant="section"`), exactly as
     income-statement's do, so an inset here only pushed them a step deeper than the same rows on
     the sibling reports. */

  .breakdown-list {
    padding: var(--space-1) 0 var(--space-2);
  }

  /* The per-account rows are `.record-row--tree` from table.css, the same
     shell the balance-sheet and income-statement trees use. They had been a
     private copy of it that differed in exactly one value — a 0.25rem block
     padding against the tree's 0.2rem — so the three reports sat at two row
     heights. Only the columns are styled here. */
  .breakdown-amount {
    margin-left: auto;
  }

  .other-months {
    margin: 0;
    padding: 0 var(--space-3);
  }

  @media (max-width: 640px) {
    .summary-cards {
      grid-template-columns: repeat(2, 1fr);
    }

    .cashflow-page :global(.chart-container) {
      height: 200px;
    }
  }
</style>
