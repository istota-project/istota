<script lang="ts">
  import { onMount } from 'svelte';
  import {
    AuthError,
    getAdminTraffic,
    getAdminTrafficRows,
    type SiteRule,
    type Traffic,
    type TrafficFilters,
    type TrafficFinding,
  } from '$lib/api';
  import {
    DEFAULT_FILTERS,
    NAMED_BY,
    URL_CHECKS,
    aboutTraffic,
    holdsAddresses,
    pathLabel,
    startedBy,
    taskPage,
  } from '$lib/admin/traffic';
  import type { SiteRuleDraft } from '$lib/admin/sites';
  import { getCurrentUser } from '$lib/userContext';
  import { formatNumber } from '$lib/usageFormat';
  import {
    Alert,
    Badge,
    Button,
    Card,
    DataTable,
    Disclosure,
    EmptyState,
    LoadState,
    Meter,
    Select,
    StatTile,
    Timestamp,
    type DataTableColumn,
  } from '@minot/ui';
  import { latest } from '@minot/ui/ui/latest';
  import { onDocumentVisible } from '@minot/ui/ui/visibility';
  import TrafficFindings from './TrafficFindings.svelte';
  import TrafficReview from './TrafficReview.svelte';
  import TrafficRows from './TrafficRows.svelte';

  interface Props {
    /** What is allowed and blocked now. Empty while it is not known. */
    sites: SiteRule[];
    /** Opens the form for a rule. */
    onrule: (draft: SiteRuleDraft) => void;
  }
  let { sites, onrule }: Props = $props();

  const identity = getCurrentUser();
  const PAGE = 50;
  /** The most rows that the server gives at once. */
  const MOST = 500;

  let filters = $state<TrafficFilters>({ ...DEFAULT_FILTERS });
  /** What is on screen, with the filters it was read for. */
  let shown = $state<{ view: Traffic; filters: TrafficFilters } | null>(null);
  let loading = $state(true);
  let loadError = $state('');
  /** The last read failed, so the rows on screen are not to come back while it is retried. */
  let failed = $state(false);
  let loadingMore = $state(false);
  let moreError = $state('');

  const loads = latest();

  const matches = $derived(
    !!shown &&
      (Object.keys(filters) as (keyof TrafficFilters)[]).every(
        (name) => shown!.filters[name] === filters[name],
      ),
  );

  async function load() {
    const current = loads.next();
    const asked = $state.snapshot(filters);
    // Reading again keeps the pages that are on screen.
    const limit = shown && matches ? Math.min(Math.max(shown.view.rows.length, PAGE), MOST) : PAGE;
    loading = true;
    loadError = '';
    try {
      const view = await getAdminTraffic(asked, limit);
      if (!current()) return;
      shown = { view, filters: asked };
      failed = false;
      moreError = '';
    } catch (e) {
      if (!current()) return;
      if (e instanceof AuthError) identity.expireSession();
      else {
        loadError = 'Could not load the traffic.';
        failed = true;
      }
    } finally {
      if (current()) loading = false;
    }
  }

  async function loadMore() {
    // Nothing is in flight that the request below could supersede.
    if (!shown || shown.view.next === null || loading || loadingMore) return;
    const { view, filters: asked } = shown;
    const current = loads.next();
    loadingMore = true;
    moreError = '';
    try {
      const page = await getAdminTrafficRows(asked, {
        offset: view.next!,
        limit: PAGE,
        upto: view.upto,
      });
      if (!current()) return;
      // A row that changed meanwhile can come twice, and the table needs each once.
      const known = new Set(view.rows.map((row) => row.id));
      view.rows = [...view.rows, ...page.rows.filter((row) => !known.has(row.id))];
      view.next = page.next;
    } catch (e) {
      if (!current()) return;
      if (e instanceof AuthError) identity.expireSession();
      else moreError = 'Could not load more.';
    } finally {
      loadingMore = false;
    }
  }

  onMount(() => {
    void load();
    const stop = onDocumentVisible(() => void load());
    return () => {
      stop();
      loads.dispose();
    };
  });

  function filter(change: Partial<TrafficFilters>) {
    filters = { ...filters, ...change };
    void load();
  }

  /** What narrows the rows. The grouping, the order and the period only arrange them. */
  const NARROWING = { user: '', path: '', named_by: '' } satisfies Partial<TrafficFilters>;
  const narrowed = $derived(!!(filters.user || filters.path || filters.named_by));

  /** Puts an answered finding in the list at once, and reads the list again. */
  function changed(finding: TrafficFinding) {
    if (shown) {
      const others = shown.view.findings.filter((other) => other.id !== finding.id);
      const at = shown.view.findings.findIndex((other) => other.id === finding.id);
      others.splice(Math.max(at, 0), 0, finding);
      shown.view.findings = others;
    }
    void load();
  }

  const GROUPS = [
    { value: 'destination', label: 'By destination' },
    { value: 'task', label: 'By task' },
  ];
  const SORTS = [
    { value: 'last', label: 'Newest first' },
    { value: 'flagged', label: 'Most flagged' },
    { value: 'count', label: 'Most contacts' },
    { value: 'sent', label: 'Most sent' },
    { value: 'received', label: 'Most received' },
  ];
  const PERIODS = [
    { value: '1', label: 'Last day' },
    { value: '7', label: 'Last 7 days' },
    { value: '30', label: 'Last 30 days' },
    { value: '90', label: 'Last 90 days' },
  ];
  const NAMED = [
    { value: '', label: 'Named by anyone' },
    ...Object.entries(NAMED_BY).map(([value, label]) => ({
      value,
      label:
        value === 'unknown'
          ? label
          : `Named by ${value === 'content' ? '' : 'the '}${label.toLowerCase()}`,
    })),
  ];
  const users = $derived([
    { value: '', label: 'All users' },
    ...(shown?.view.users ?? []).map((user) => ({ value: user.user_id, label: user.display_name })),
  ]);
  const paths = $derived([
    { value: '', label: 'All paths' },
    ...(shown?.view.paths.covered ?? []).map((path) => ({ value: path.key, label: path.label })),
  ]);

  /** Every address that was checked, opened or not. */
  const checkedIn = ({ count, held, stopped }: Traffic['url_checks']) =>
    count + (held ?? 0) + (stopped ?? 0);

  type Covered = Traffic['paths']['covered'][number];
  type NotCovered = Traffic['paths']['not_covered'][number];
  type Gap = Traffic['paths']['incomplete'][number];
  const coveredColumns: DataTableColumn<Covered>[] = [
    { key: 'label', label: 'Recorded', value: (path) => path.label, width: '13rem', primary: true },
    { key: 'sentence', label: 'What', value: (path) => path.sentence, grow: true },
    {
      key: 'last',
      label: 'Last',
      value: (path) => path.last_seen,
      width: '7rem',
      align: 'end',
      cardHidden: true,
    },
  ];
  const notCoveredColumns: DataTableColumn<NotCovered>[] = [
    {
      key: 'label',
      label: 'Not recorded',
      value: (path) => path.label,
      width: '13rem',
      primary: true,
    },
    { key: 'reason', label: 'Why', value: (path) => path.reason, grow: true },
  ];
  const gapColumns: DataTableColumn<Gap>[] = [
    { key: 'task', label: 'Incomplete', value: (gap) => gap.task_id, grow: true, primary: true },
    { key: 'path', label: 'Path', value: (gap) => gap.path, width: '13rem' },
    {
      key: 'last',
      label: 'Last',
      value: (gap) => gap.last_seen,
      width: '7rem',
      align: 'end',
      cardHidden: true,
    },
  ];
</script>

{#snippet coveredCell(path: Covered, col: DataTableColumn<Covered>)}
  {#if col.key === 'label'}
    <span class="covered">
      <span class="title-card">{path.label}</span>
      <span class="caption card-only">
        <Timestamp value={path.last_seen} format="relative" empty="None yet" />
      </span>
    </span>
  {:else if col.key === 'last'}
    <Timestamp value={path.last_seen} format="relative" empty="None yet" />
  {:else}
    <span class="muted">{path.sentence}</span>
  {/if}
{/snippet}

{#snippet notCoveredCell(path: NotCovered, col: DataTableColumn<NotCovered>)}
  {#if col.key === 'label'}
    <span class="covered">
      <span class="title-card">{path.label}</span>
      <!-- A phone has no column header to say it. -->
      <span class="card-only"><Badge size="sm" variant="neutral">Not recorded</Badge></span>
    </span>
  {:else}
    <span class="muted">{path.reason}</span>
  {/if}
{/snippet}

{#snippet gapCell(gap: Gap, col: DataTableColumn<Gap>)}
  {#if col.key === 'task'}
    <span class="covered">
      <span>
        <a href={taskPage(gap.task_id, 'network')} aria-label="Task {gap.task_id}">#{gap.task_id}</a
        >
        <span class="muted">{startedBy(gap)}, {gap.user.display_name}</span>
      </span>
      <span class="card-only"><Badge size="sm" variant="warn">Incomplete</Badge></span>
    </span>
  {:else if col.key === 'path'}
    {shown ? pathLabel(shown.view.paths, gap.path) : gap.path}
  {:else}
    <Timestamp value={gap.last_seen} format="relative" />
  {/if}
{/snippet}

<section class="traffic" aria-labelledby="traffic-title">
  <header>
    <h2 class="title-page" id="traffic-title">Traffic</h2>
    <p class="description">
      What tasks sent out.
      {#if shown}{aboutTraffic(shown.view)}{/if}
    </p>
  </header>

  <LoadState
    scope="card"
    {loading}
    error={loadError}
    hasData={!!shown}
    announce={!shown}
    loadingLabel="Loading traffic…"
    onRetry={load}
  >
    {#if shown}
      {@const view = shown.view}
      {#if view.evidence_full}
        <Alert appearance="inline">
          There is no room for more transcripts. Close findings to make room.
        </Alert>
      {/if}
      <TrafficFindings
        findings={view.findings}
        paths={view.paths}
        {sites}
        {onrule}
        onchanged={changed}
        onstale={load}
      />
      {#if view.review || view.reviews.length}
        <TrafficReview on={view.review} reviews={view.reviews} paths={view.paths} />
      {/if}

      <div class="filters toolbar control-row">
        <Select
          value={filters.group}
          options={GROUPS}
          ariaLabel="Group"
          minChars={13}
          onValueChange={(group) => filter({ group: group as TrafficFilters['group'] })}
        />
        <Select
          value={filters.sort}
          options={SORTS}
          ariaLabel="Sort"
          minChars={13}
          onValueChange={(sort) => filter({ sort: sort as TrafficFilters['sort'] })}
        />
        <Select
          value={filters.days}
          options={PERIODS}
          ariaLabel="Period"
          minChars={11}
          onValueChange={(days) => filter({ days: days as TrafficFilters['days'] })}
        />
        <Select
          value={filters.user}
          options={users}
          ariaLabel="User"
          minChars={11}
          onValueChange={(user) => filter({ user })}
        />
        <Select
          value={filters.path}
          options={paths}
          ariaLabel="Path"
          minChars={13}
          onValueChange={(path) => filter({ path })}
        />
        <Select
          value={filters.named_by}
          options={NAMED}
          ariaLabel="Named by"
          minChars={16}
          onValueChange={(who) => filter({ named_by: who as TrafficFilters['named_by'] })}
        />
        {#if narrowed}
          <Button variant="secondary" onclick={() => filter(NARROWING)}>Clear filters</Button>
        {/if}
      </div>

      <LoadState
        scope="card"
        {loading}
        error={loadError}
        loadingLabel="Loading traffic…"
        hasData={matches || (loading && !failed)}
        onRetry={load}
      >
        <!-- Another filter is another list: its pane starts at the top, with nothing open. -->
        {#key JSON.stringify(shown.filters)}
          <TrafficRows
            rows={view.rows}
            total={view.total}
            group={shown.filters.group}
            paths={view.paths}
            {sites}
            {onrule}
            fresh={!view.users.length}
            hasMore={view.next !== null}
            loadingMore={loadingMore || loading}
            {moreError}
            onmore={loadMore}
          />
        {/key}

        {@const checked = checkedIn(view.url_checks)}
        <Card title="URL checks">
          {#snippet status()}
            {#if holdsAddresses(view)}
              <Badge
                size="sm"
                variant="info"
                title="A flagged address waits for the user, or is blocked when nobody is there"
                >Held</Badge
              >
            {:else}
              <Badge size="sm" variant="neutral" title="A flagged address is opened all the same"
                >Only counted</Badge
              >
            {/if}
          {/snippet}
          {#if checked}
            {@const { count, composed, would_stop, held, stopped, cleared, checks } =
              view.url_checks}
            <div class="card-grid tiles">
              <StatTile label="Fetches" value={formatNumber(count)} />
              <StatTile label="By the model" value={formatNumber(composed)} />
              <StatTile label="Flagged" value={formatNumber(would_stop)} />
              {#if holdsAddresses(view) || held || stopped}
                <StatTile label="Asked" value={formatNumber(held ?? 0)} />
                <StatTile label="Blocked" value={formatNumber(stopped ?? 0)} />
              {/if}
              {#if (holdsAddresses(view) && view.mode?.classifier) || cleared}
                <StatTile label="Cleared" value={formatNumber(cleared ?? 0)} />
              {/if}
            </div>
            <ul class="divided-list">
              {#each URL_CHECKS as check (check.key)}
                {@const failed = checks[check.key] ?? 0}
                <li class="check">
                  <span>{check.label}</span>
                  <Meter
                    class="share"
                    value={failed}
                    max={checked}
                    label="{check.label}, share of all addresses"
                  />
                  <span class="num"
                    >{formatNumber(failed)}
                    <span class="muted">of {formatNumber(checked)}</span></span
                  >
                </li>
              {/each}
            </ul>
          {:else}
            <EmptyState size="sm">No web pages were fetched.</EmptyState>
          {/if}
        </Card>
      </LoadState>

      <div class="coverage">
        <Disclosure variant="card" summary="Coverage">
          {#snippet trailing()}
            {#if view.paths.incomplete.length}<Badge size="sm" variant="warn">Gaps</Badge>{/if}
          {/snippet}
          {#if view.paths.incomplete.length}
            <DataTable
              columns={gapColumns}
              rows={view.paths.incomplete}
              cell={gapCell}
              rowKey={(gap) => gap.id}
              label="Tasks with an incomplete record"
              bleed
              cards
            />
          {/if}
          <DataTable
            columns={coveredColumns}
            rows={view.paths.covered}
            cell={coveredCell}
            rowKey={(path) => path.key}
            label="What is recorded"
            bleed
            cards
          />
          <DataTable
            columns={notCoveredColumns}
            rows={view.paths.not_covered}
            cell={notCoveredCell}
            rowKey={(path) => path.key}
            label="What is not recorded"
            bleed
            cards
          />
        </Disclosure>
      </div>
    {/if}
  </LoadState>
</section>

<style>
  .traffic {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
    margin-top: var(--space-4);
  }
  /* One line, as wide as the cards below it. */
  header > .description {
    max-width: none;
  }
  /* A floored label is centred in its floor, which looks like an indent. */
  .filters :global(.ui-select-label) {
    text-align: start;
  }
  /* One list after another: a band, as the card's own head is, starts the next. */
  .coverage :global(.table-scroll:not(:first-child) thead) {
    background: var(--card-head-bg);
  }
  .tiles {
    --card-min: 5.5rem;
  }
  .check {
    display: grid;
    grid-template-columns: 11rem minmax(0, 1fr) minmax(6rem, max-content);
    align-items: center;
    gap: var(--space-1) var(--space-4);
  }
  .check > .num {
    text-align: right;
  }
  .covered {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    justify-content: space-between;
    gap: var(--space-1) var(--space-2);
  }
  @media (max-width: 640px) {
    /* Two to a line and all of one width; the button has a line of its own. */
    .filters {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    .filters > :global(:nth-child(n + 7)) {
      grid-column: 1 / -1;
    }
    .check {
      grid-template-columns: minmax(0, 1fr) max-content;
    }
    .check > :global(.share) {
      grid-column: 1 / -1;
      grid-row: 2;
    }
  }
</style>
