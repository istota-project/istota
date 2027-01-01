<script lang="ts">
  import { base } from '$app/paths';
  import { page } from '$app/state';
  import { selectedReportYear } from '$lib/money/stores/transactions';
  import { HeaderNav, Select } from '@minot/ui';

  let { children } = $props();

  const currentYear = new Date().getFullYear();
  const years = Array.from({ length: 11 }, (_, i) => currentYear - i);

  function isActive(path: string): boolean {
    return page.url.pathname.startsWith(`${base}${path}`);
  }

  const yearOptions = $derived([
    { value: '', label: 'All' },
    ...years.map((y) => ({ value: String(y), label: String(y) })),
  ]);
  const selectedYearValue = $derived($selectedReportYear ? String($selectedReportYear) : '');

  const navItems = $derived([
    {
      href: `${base}/money/reports/cash-flow`,
      label: 'Cash flow',
      active: isActive('/money/reports/cash-flow'),
    },
    {
      href: `${base}/money/reports/income-statement`,
      label: 'Income statement',
      active: isActive('/money/reports/income-statement'),
    },
    {
      href: `${base}/money/reports/balance-sheet`,
      label: 'Balance sheet',
      active: isActive('/money/reports/balance-sheet'),
    },
  ]);
</script>

<div class="money-section-header reports-header">
  <!-- Field tier at both widths: the inline links, and the Select they collapse
       into below 768px. Either way the nav comes out at the height and corner
       of the year filter beside it, so the header is one band rather than a
       tall control next to short ones — and it stays that height in a sibling
       section that has no filter. The app bar's compact pills above are what
       this should read as different from. -->
  <div class="money-section-nav control-row">
    <HeaderNav items={navItems} ariaLabel="Report" />
  </div>
  <div class="money-section-tools control-row">
    <Select
      value={selectedYearValue}
      options={yearOptions}
      onValueChange={(v) => selectedReportYear.set(v === '' ? 0 : Number(v))}
      ariaLabel="Year"
      minChars={4}
    />
  </div>
</div>

<!-- The frame goes inside the scroller, so the scrollbar stays at the pane's
     edge; the header above stays full-bleed, like portfolio's. `.report-frame`
     rides on the same element as the cap, mirroring `content-frame
     health-frame` — its rules are whole-selector `:global()`, so they match
     from wherever it sits. -->
<!-- Keyed because this is the scroller, not the shell's pane, and it outlives
     the page inside it: a new element starts the next sub-route at the top. -->
{#key page.url.pathname}
  <div class="money-section-body">
    <div class="content-frame report-frame">
      {@render children()}
    </div>
  </div>
{/key}

<style>
  /* The `.reports-header` modifier on the header above is what reorders the
     year filter and the collapsed section nav onto one row below 768px. Its
     rules live with the rest of the `.money-*` shell in routes/money/+layout,
     which is where that shell is defined and the only place the design lint
     allows those globals to be written. */

  /* The report page's own inset, which all three declared identically as
     `.cashflow-page` / `.report-content` — the same rule under two names, so
     retuning it meant finding three copies and the top edge could drift a step
     on one page without anything saying so. It belongs to the shell; the
     section headers inside it are `Disclosure variant="section"`.

     The block padding is a step up from the `--space-2` those copies carried:
     at that value the first section header sat almost against the section
     bar above it, which reads as the report being clipped rather than as it
     starting. Inline is unchanged at `--space-3`, the edge the whole money
     section is fixed to. */
  .report-frame {
    padding: var(--space-4) var(--space-3);
  }

  /* An empty state measures its own distance from the bar above it. */
  .report-frame:has(> :global(.empty-state)) {
    padding-top: 0;
  }
</style>
