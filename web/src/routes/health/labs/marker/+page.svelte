<script lang="ts">
  import { onDestroy, onMount, untrack } from 'svelte';
  import { theme } from '$lib/stores/theme';
  import { chartChrome } from '$lib/chartTheme';
  import { base } from '$app/paths';
  import { page } from '$app/state';
  import {
    Chart,
    LineController,
    LineElement,
    PointElement,
    CategoryScale,
    LinearScale,
    Tooltip,
    Filler,
  } from 'chart.js';
  import {
    getBiomarkerExplainer,
    healthBiomarkerRefs,
    healthBiomarkerTrend,
    type BiomarkerExplainer,
    type BiomarkerRef,
    type BiomarkerTrend,
    type BiomarkerTrendPoint,
  } from '$lib/api';
  import { formatDate } from '@minot/ui/dateFormat';
  import LabFlag from '$lib/components/health/LabFlag.svelte';
  import RecordColumns from '$lib/components/health/RecordColumns.svelte';
  import { formatRange, markerText } from '$lib/health/labs';
  import {
    Alert,
    Badge,
    Button,
    Card,
    DataTable,
    EmptyState,
    LoadState,
    PageHeader,
    Spinner,
    type DataTableColumn,
  } from '@minot/ui';

  Chart.register(
    LineController,
    LineElement,
    PointElement,
    CategoryScale,
    LinearScale,
    Tooltip,
    Filler,
  );

  // Read the canonical biomarker name from ?name=… so this page is
  // statically prerenderable under adapter-static.
  let name = $derived(page.url.searchParams.get('name') ?? '');

  let loading = $state(true);
  let error = $state('');
  let trend = $state<BiomarkerTrend | null>(null);
  let ref = $state<BiomarkerRef | null>(null);
  let related: BiomarkerRef[] = $state([]);

  let chartCanvas: HTMLCanvasElement | undefined = $state();
  let chart: Chart | undefined;

  let explainer: BiomarkerExplainer | null = $state(null);
  let explainerLoading = $state(false);
  let explainerError = $state('');

  function latestDirection(): 'high' | 'low' | null {
    if (!trend || trend.points.length === 0) return null;
    const latest = trend.points[trend.points.length - 1];
    if (latest.flag === 'H' || latest.flag === 'C') return 'high';
    if (latest.flag === 'L') return 'low';
    // Fallback when the panel didn't carry a flag — compare against
    // the canonical range we already loaded.
    if (trend.ref_range_high != null && latest.value > trend.ref_range_high) return 'high';
    if (trend.ref_range_low != null && latest.value < trend.ref_range_low) return 'low';
    return null;
  }

  async function loadExplainer() {
    const direction = latestDirection();
    if (!direction || !trend) {
      explainer = null;
      return;
    }
    explainerLoading = true;
    explainerError = '';
    try {
      explainer = await getBiomarkerExplainer(trend.name, direction);
    } catch (e) {
      explainerError = e instanceof Error ? e.message : 'Failed to load alert';
      explainer = null;
    } finally {
      explainerLoading = false;
    }
  }

  async function load() {
    loading = true;
    error = '';
    try {
      const [t, refsResp] = await Promise.all([healthBiomarkerTrend(name), healthBiomarkerRefs()]);
      trend = t;
      ref = refsResp.refs.find((r) => r.name === name) || null;
      if (ref) {
        related = refsResp.refs.filter((r) => r.category === ref!.category && r.name !== ref!.name);
      } else {
        related = [];
      }
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to load biomarker history';
    } finally {
      loading = false;
    }
  }

  function renderChart() {
    if (!chartCanvas || !trend) return;
    if (chart) {
      chart.destroy();
      chart = undefined;
    }
    const labels = trend.points.map((p) =>
      formatDate(p.drawn_at, { year: 'numeric', month: 'short' }),
    );
    const values = trend.points.map((p) => p.value);
    const high = trend.ref_range_high;
    const low = trend.ref_range_low;
    /* design-lint-allow: data viz — Chart.js is handed a config object and
       never reads the cascade, so it cannot resolve var(). The out-of-range
       zone fill and the dashed reference lines below are series colours. */
    const OUT_OF_RANGE = 'rgba(204, 102, 102, 0.22)';

    const datasets: any[] = [];

    // Out-of-range fill: an invisible duplicate of the line, with a
    // fill anchored to the high threshold. Chart.js paints the region
    // between the line and y=high in `above` when the line is above
    // it, and `below` otherwise — so only the over-the-bound area
    // gets the red wash.
    if (high != null) {
      datasets.push({
        label: '_high_band',
        data: values,
        borderColor: 'transparent',
        borderWidth: 0,
        pointRadius: 0,
        tension: 0.25,
        fill: {
          target: { value: high },
          above: OUT_OF_RANGE,
          below: 'transparent',
        },
      });
    }
    // Same trick on the low side — the region between the line and
    // y=low is filled red when the line dips below it.
    if (low != null) {
      datasets.push({
        label: '_low_band',
        data: values,
        borderColor: 'transparent',
        borderWidth: 0,
        pointRadius: 0,
        tension: 0.25,
        fill: {
          target: { value: low },
          above: 'transparent',
          below: OUT_OF_RANGE,
        },
      });
    }

    // Main visible line — sits on top of the fills.
    datasets.push({
      label: trend.display_name || trend.name,
      data: values,
      // design-lint-allow: data-viz — Chart.js series color.
      borderColor: '#7aa3d8',
      backgroundColor: 'transparent',
      borderWidth: 2,
      tension: 0.25,
      fill: false,
      pointRadius: 3,
      pointHoverRadius: 6,
    });

    // Dashed threshold markers so the boundary is visible even when
    // the line stays well clear of it.
    if (low != null) {
      datasets.push({
        label: '_low_marker',
        data: values.map(() => low),
        /* design-lint-allow: data viz — a Chart.js series colour. */
        borderColor: 'rgba(204, 102, 102, 0.5)',
        borderDash: [4, 4],
        borderWidth: 1,
        pointRadius: 0,
        fill: false,
        tension: 0,
      });
    }
    if (high != null) {
      datasets.push({
        label: '_high_marker',
        data: values.map(() => high),
        /* design-lint-allow: data viz — a Chart.js series colour. */
        borderColor: 'rgba(204, 102, 102, 0.5)',
        borderDash: [4, 4],
        borderWidth: 1,
        pointRadius: 0,
        fill: false,
        tension: 0,
      });
    }

    const chrome = chartChrome();
    chart = new Chart(chartCanvas, {
      type: 'line',
      data: { labels, datasets },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { display: false },
          tooltip: {
            mode: 'index',
            intersect: false,
            // Hide the helper datasets from the tooltip; only the
            // real line carries meaningful values.
            filter: (item) => !String(item.dataset.label || '').startsWith('_'),
          },
        },
        scales: {
          x: { grid: { color: chrome.grid }, ticks: { color: chrome.tick } },
          y: {
            grid: { color: chrome.grid },
            ticks: { color: chrome.tick },
            beginAtZero: false,
          },
        },
      },
    });
  }

  $effect(() => {
    name;
    untrack(load);
  });

  $effect(() => {
    trend;
    // Chart.js holds its colors as plain config, so a theme flip needs a
    // rebuild — reading $theme here makes this effect depend on it.
    $theme;
    untrack(() => queueMicrotask(renderChart));
  });

  $effect(() => {
    trend;
    untrack(loadExplainer);
  });

  function encodeMarker(n: string): string {
    return encodeURIComponent(n);
  }

  /** "Up 7.3% over 4 measurements", from the first to the last. */
  function trendSummary(): string {
    if (!trend || trend.points.length < 2) return '';
    const first = trend.points[0].value;
    const last = trend.points[trend.points.length - 1].value;
    const pct = first !== 0 ? ((last - first) / first) * 100 : 0;
    const change =
      Math.abs(pct) < 1
        ? 'Steady'
        : `${pct > 0 ? 'Up' : 'Down'} ${Math.abs(Math.round(pct * 10) / 10)}%`;
    return `${change} over ${trend.points.length} measurements`;
  }

  const history = $derived([...(trend?.points ?? [])].reverse());

  const latestText = $derived.by(() => {
    const point = history[0];
    return point ? `${point.value} ${point.unit}, ${formatDate(point.drawn_at)}` : '';
  });

  const facts = $derived.by(() => {
    if (!trend) return [];
    const range = formatRange(trend.ref_range_low, trend.ref_range_high);
    return [
      { label: 'Latest', value: latestText },
      { label: 'Trend', value: trendSummary() },
      { label: 'Reference range', value: range && `${range} ${trend.unit ?? ''}`.trim() },
      { label: 'Category', value: ref?.category },
      { label: 'Also called', value: ref?.aliases.join(', ') },
    ].filter((f) => f.value);
  });

  const columns: DataTableColumn<BiomarkerTrendPoint>[] = [
    { key: 'date', label: 'Date', value: (p) => p.drawn_at, primary: true, grow: true },
    { key: 'value', label: 'Value', value: (p) => p.value, width: '45%' },
    { key: 'flag', label: 'Flag', value: (p) => p.flag, width: '5rem' },
  ];

  onMount(load);
  onDestroy(() => {
    chart?.destroy();
    chart = undefined;
  });
</script>

{#snippet cell(p: BiomarkerTrendPoint, col: DataTableColumn<BiomarkerTrendPoint>)}
  {#if col.key === 'date'}
    {formatDate(p.drawn_at)}
  {:else if col.key === 'value'}
    <span class="num">{p.value}</span> <span class="muted">{p.unit}</span>
  {:else if p.flag}
    <LabFlag flag={p.flag} />
  {/if}
{/snippet}

<LoadState {loading} {error} onRetry={load}>
  {#if trend}
    <PageHeader
      title={ref?.display_name || markerText(trend.name)}
      back={{ href: `${base}/health/labs`, label: 'Labs' }}
      badge={latestDirection() ? status : undefined}
    />

    <div class="vstack sections">
      <Card>
        {#if trend.points.length === 0}
          <EmptyState>No measurements recorded for this biomarker yet.</EmptyState>
        {:else}
          {#if trend.unit_mismatch}
            <Alert appearance="inline" variant="warn">
              Measurements use different units across panels. The chart shows raw values without
              conversion.
            </Alert>
          {/if}
          <div class="chart-wrap"><canvas bind:this={chartCanvas}></canvas></div>
        {/if}
      </Card>

      <RecordColumns>
        {#if latestDirection()}
          <Card
            title="What a {latestDirection()} reading can indicate"
            description={explainer?.disclaimer}
          >
            {#if explainerLoading}
              <Spinner size="sm" label="Generating context…" />
            {:else if explainerError}
              <Alert appearance="inline" variant="danger">{explainerError}</Alert>
            {:else if explainer}
              <p>{explainer.summary}</p>
              {#if explainer.causes.length > 0}
                <h3>What might contribute</h3>
                <ul class="points">
                  {#each explainer.causes as c}<li>{c}</li>{/each}
                </ul>
              {/if}
              {#if explainer.mitigations.length > 0}
                <h3>Things to consider</h3>
                <ul class="points">
                  {#each explainer.mitigations as m}<li>{m}</li>{/each}
                </ul>
              {/if}
            {/if}
          </Card>
        {/if}
        {#if history.length > 0}
          <Card title="History ({history.length})">
            <DataTable
              rows={history}
              {columns}
              {cell}
              label="History"
              rowKey={(p) => history.indexOf(p)}
              onCard
              bleed
            />
          </Card>
        {/if}
        {#snippet aside()}
          <Card title="About this marker">
            {#if ref?.description}<p>{ref.description}</p>{/if}
            <dl class="kv">
              {#each facts as f (f.label)}
                <dt>{f.label}</dt>
                <dd>{f.value}</dd>
              {/each}
            </dl>
          </Card>
          {#if related.length > 0}
            <Card title="Related markers">
              <div class="hstack wrap">
                {#each related as r (r.name)}
                  <Button size="sm" href="{base}/health/labs/marker?name={encodeMarker(r.name)}"
                    >{r.display_name}</Button
                  >
                {/each}
              </div>
            </Card>
          {/if}
        {/snippet}
      </RecordColumns>
    </div>
  {/if}
</LoadState>

{#snippet status()}
  <Badge size="sm" variant={latestDirection() === 'high' ? 'danger' : 'info'}
    >{latestDirection() === 'high' ? 'Above range' : 'Below range'}</Badge
  >
{/snippet}

<style>
  .sections {
    --vstack-gap: var(--space-4);
  }
  .chart-wrap {
    height: 340px;
  }
  .points {
    padding-left: var(--space-4);
  }
  @media (max-width: 768px) {
    .chart-wrap {
      height: 240px;
    }
  }
</style>
