<script lang="ts">
  import { onMount } from 'svelte';
  import {
    getBusinessSettings,
    getRevenueRegister,
    revenueRegisterCsvUrl,
    type EntityRow,
    type ExemptLimitStatus,
    type RevenueRegisterResponse,
    type RevenueRegisterRow,
  } from '$lib/money/api';
  import { Alert, Badge, Button, EmptyState, LoadState, Select } from '@minot/ui';
  import { Download } from '@lucide/svelte';
  import { formatDate } from '@minot/ui/dateFormat';
  import { latest } from '@minot/ui/ui/latest';
  import { formatDecimal } from '$lib/format';
  import { exemptLimitSummary, exemptLimitWarning } from '$lib/money/exemptLimit';

  const thisYear = new Date().getFullYear();
  const yearOptions = [
    { value: '', label: 'All' },
    ...Array.from({ length: 5 }, (_, i) => {
      const year = String(thisYear - i);
      return { value: year, label: year };
    }),
  ];

  let entities: EntityRow[] = $state([]);
  let entity = $state('');
  /** '' for all years. */
  let year = $state('');
  let register = $state<RevenueRegisterResponse | null>(null);
  let loading = $state(true);
  let error = $state('');
  const loads = latest();

  const entityOptions = $derived(entities.map((e) => ({ value: e.key, label: e.name || e.key })));

  async function load() {
    const isCurrent = loads.next();
    loading = true;
    error = '';
    try {
      if (entities.length === 0) {
        const settings = await getBusinessSettings();
        if (!isCurrent()) return;
        entities = settings.entities.filter((e) => e.jurisdiction === 'PL');
        if (!entity && entities.length > 0) entity = entities[0].key;
      }
      if (!entity) {
        register = null;
        return;
      }
      const answer = await getRevenueRegister(entity, Number(year) || undefined);
      if (!isCurrent()) return;
      register = answer;
    } catch (e) {
      if (!isCurrent()) return;
      error = e instanceof Error ? e.message : 'Failed to load the revenue register';
    } finally {
      if (isCurrent()) loading = false;
    }
  }

  onMount(load);

  function pick(next: { entity?: string; year?: string }) {
    if (next.entity !== undefined) entity = next.entity;
    if (next.year !== undefined) year = next.year;
    void load();
  }

  // An unclear record lets the tax office apply the highest rate, so the rows
  // that need attention come first; the rest keep their Lp order.
  const rows: RevenueRegisterRow[] = $derived(
    register
      ? [...register.rows.filter((r) => r.flagged), ...register.rows.filter((r) => !r.flagged)]
      : [],
  );
  const flaggedCount = $derived(rows.filter((r) => r.flagged).length);
  const limit = $derived(register?.exempt_limit ?? null);
  const limitWarning = $derived(
    limit ? exemptLimitWarning(limit, register?.entity_name || entity) : null,
  );

  function amount(value: string | null): string {
    return value === null ? '—' : formatDecimal(Number(value));
  }

  function rateLabel(key: string): string {
    return key === '?' ? 'No rate' : `${key}%`;
  }
</script>

{#snippet limitYearNote(status: ExemptLimitStatus)}
  {#if status.fallback}
    The limit for {status.year} is not in Istota's data yet; this uses {status.limit_year}'s.
  {/if}
{/snippet}

<div class="register-content">
  <LoadState
    {loading}
    {error}
    empty={!register || register.rows.length === 0}
    hasData={register !== null}
    onRetry={load}
  >
    {#snippet header()}
      <div class="money-toolbar toolbar toolbar--bar control-row">
        <span class="caption num">
          {register?.rows.length ?? 0} entries{flaggedCount ? ` (${flaggedCount} to check)` : ''}
        </span>
        <div class="hstack">
          {#if entityOptions.length > 1}
            <Select
              value={entity}
              options={entityOptions}
              onValueChange={(v) => pick({ entity: v })}
              ariaLabel="Entity"
            />
          {/if}
          <Select
            value={year}
            options={yearOptions}
            onValueChange={(v) => pick({ year: v })}
            ariaLabel="Year"
            minChars={4}
          />
          {#if entity}
            <Button
              variant="secondary"
              href={revenueRegisterCsvUrl(entity, Number(year) || undefined)}
              download=""
              reload
            >
              <Download size={16} aria-hidden="true" /> CSV
            </Button>
          {/if}
        </div>
      </div>
      {#if limit}
        <div class="money-notice-bar">
          {#if limitWarning}
            <Alert variant={limitWarning.variant} title={limitWarning.title}>
              {limitWarning.body}
              {@render limitYearNote(limit)}
            </Alert>
          {:else}
            <Alert variant="info" title="VAT exemption">
              {exemptLimitSummary(limit)}
              {@render limitYearNote(limit)}
            </Alert>
          {/if}
        </div>
      {/if}
    {/snippet}
    {#snippet emptyState()}
      {#if entities.length === 0}
        <EmptyState
          >No entity has a Polish jurisdiction. Set one on an entity in Settings → Invoicing.</EmptyState
        >
      {:else}
        <EmptyState>No revenue recorded{year ? ` for ${year}` : ''}.</EmptyState>
      {/if}
    {/snippet}
    <div class="record-list">
      <div class="record-header micro-label">
        <span class="reg-lp num">Lp</span>
        <span class="reg-date">Revenue</span>
        <span class="reg-document">Document</span>
        <span class="reg-client">Client</span>
        <span class="reg-amount num">Amount</span>
        <span class="reg-pln num">PLN</span>
        <span class="reg-rates">Ryczałt</span>
      </div>
      {#each rows as row (row.document)}
        <div class="record-row" class:flagged={row.flagged}>
          <span class="reg-lp num">{row.lp}</span>
          <span class="reg-date">
            {formatDate(row.revenue_date)}
            {#if row.entry_date !== row.revenue_date}
              <span class="caption">issued {formatDate(row.entry_date)}</span>
            {/if}
          </span>
          <span class="reg-document">{row.document}</span>
          <span class="reg-client">
            {row.client}
            <span class="reg-inline caption num"
              >{row.document} · {amount(row.amount)} {row.currency}</span
            >
            {#if row.note}
              <span class="note caption">
                <Badge size="sm" variant="warn" uppercase={false}>check</Badge>
                {row.note}
              </span>
            {/if}
          </span>
          <span class="reg-amount num">
            {amount(row.amount)}
            <span class="caption">{row.currency}</span>
          </span>
          <span class="reg-pln num">
            {amount(row.amount_pln)}
            {#if row.rate}
              <span class="caption" title={`NBP table ${row.rate.ref} of ${row.rate.rate_date}`}
                >@ {row.rate.rate}</span
              >
            {/if}
          </span>
          <span class="reg-rates">
            {#each Object.entries(row.by_rate) as [key, value] (key)}
              <span class:missing={key === '?'}>{rateLabel(key)} {amount(value)}</span>
            {/each}
          </span>
        </div>
      {/each}
      {#if register}
        <div class="totals">
          {#each Object.entries(register.totals.by_rate) as [key, value] (key)}
            <div class="total-row" class:missing={key === '?'}>
              <span>{rateLabel(key)}</span>
              <span class="num">{amount(value)} PLN</span>
            </div>
          {/each}
          <div class="total-row grand">
            <span>Total</span>
            <span class="num">{amount(register.totals.total)} PLN</span>
          </div>
          {#if register.totals.unconverted > 0}
            <p class="caption">
              {register.totals.unconverted} entries have no NBP rate yet and are left out of the totals.
            </p>
          {/if}
        </div>
      {/if}
    </div>
  </LoadState>
</div>

<style>
  .register-content {
    display: flex;
    flex-direction: column;
    flex: 1;
    min-height: 0;
  }

  /* Columns only — the record rows are table.css's, the toolbar is
     moneyTable.css's. */
  /* Fixed widths, so a second line in one row cannot move its columns. */
  .reg-lp {
    width: 2rem;
    flex-shrink: 0;
  }

  .reg-date {
    display: flex;
    flex-direction: column;
    width: 8rem;
    flex-shrink: 0;
    font-size: var(--text-xs);
  }

  .reg-document {
    font-family: var(--font-mono);
    font-size: var(--text-xs);
    color: var(--text-muted);
    width: 7rem;
    flex-shrink: 0;
  }

  .reg-client {
    display: flex;
    flex-direction: column;
    flex: 1;
    min-width: 0;
    color: var(--text-primary);
    font-weight: var(--weight-medium);
  }

  .note {
    display: inline-flex;
    align-items: center;
    gap: var(--space-1);
    font-weight: var(--weight-regular);
  }

  .reg-amount,
  .reg-pln {
    display: flex;
    flex-direction: column;
    width: 7rem;
    flex-shrink: 0;
  }

  .reg-rates {
    display: flex;
    flex-direction: column;
    width: 9rem;
    flex-shrink: 0;
    font-size: var(--text-xs);
    color: var(--text-secondary);
  }

  .missing {
    color: var(--status-danger-fg);
  }

  /* Under the amount columns, inset as the rows are. */
  .totals {
    width: 18rem;
    max-width: calc(100% - 2 * var(--space-3));
    margin: var(--space-3) var(--space-3) var(--space-4) auto;
  }

  .total-row {
    display: flex;
    justify-content: space-between;
    gap: var(--space-4);
    padding: var(--space-1) 0;
    font-size: var(--text-sm);
  }

  .total-row.grand {
    border-top: 1px solid var(--border-subtle);
    font-weight: var(--weight-semibold);
  }

  /* A phone's columns: the date, the client and the PLN figure. The
     document and the invoice's own amount go under the client's name. */
  .reg-inline {
    display: none;
    font-weight: var(--weight-regular);
  }

  @media (max-width: 640px) {
    .reg-lp,
    .reg-document,
    .reg-amount,
    .reg-rates {
      display: none;
    }

    .reg-inline {
      display: block;
    }

    .reg-date {
      width: 5.5rem;
    }

    .reg-pln {
      width: 5rem;
    }
  }
</style>
