<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    deleteFeedSource,
    getFeedSources,
    refreshFeedSource,
    removeNewsletter,
    restoreNewsletter,
    type FeedNewsletter,
    type FeedSource,
    type FeedSourcesResponse,
    type GmailAccess,
  } from '$lib/api';
  import FeedNewsletterModal, {
    type NewsletterMode,
  } from '$lib/components/FeedNewsletterModal.svelte';
  import FeedSourceModal from '$lib/components/FeedSourceModal.svelte';
  import { invalidateNavUnreadCounts } from '$lib/stores/navUnread';
  import {
    Alert,
    Button,
    Card,
    ConfirmDialog,
    DataTable,
    Disclosure,
    EmptyState,
    KebabMenu,
    LoadState,
    Timestamp,
    type DataTableColumn,
    type KebabItem,
    type SelectOption,
  } from '@minot/ui';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { failureMessage } from '@minot/ui/ui/failure';
  import { latest } from '@minot/ui/ui/latest';
  import { onDocumentVisible } from '@minot/ui/ui/visibility';

  /**
   * The Gmail labels that are read into feeds. Everything here acts at once
   * through its own routes, so it is no part of the page's draft and its Save.
   */

  /** One feed: the newsletters merged into it are one row. */
  interface NewsletterRow {
    feedId: number;
    newsletters: FeedNewsletter[];
  }

  const ACCESS: Record<Exclude<GmailAccess, 'ok'>, { problem: string; link: string }> = {
    not_connected: {
      problem: 'Google is not connected, so Istota cannot read your Gmail labels.',
      link: 'Connect Google',
    },
    access_not_granted: {
      problem: 'Google is connected, but not with access to Gmail.',
      link: 'Allow Gmail',
    },
    reconnect_needed: {
      problem: 'Google no longer accepts the connection. Connect it again.',
      link: 'Reconnect Google',
    },
  };

  const columns: DataTableColumn<NewsletterRow>[] = [
    {
      key: 'title',
      label: 'Newsletter',
      value: (row) => row.newsletters[0].title,
      grow: true,
      primary: true,
    },
    {
      key: 'category',
      label: 'Category',
      value: (row) => categoryTitle(row.newsletters[0].category),
      width: '9rem',
      class: 'newsletter-fact newsletter-category',
    },
    {
      key: 'last_issue',
      label: 'Last issue',
      value: (row) => row.newsletters[0].last_issue_at,
      width: '8rem',
      class: 'newsletter-fact',
    },
    {
      key: 'actions',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ];

  let data = $state<FeedSourcesResponse | null>(null);
  let loading = $state(true);
  let error = $state('');
  let restoring: number | null = $state(null);

  let sourceForm: { source: FeedSource | null } | null = $state(null);
  let newsletterForm: {
    mode: NewsletterMode;
    source: FeedSource;
    newsletter: FeedNewsletter;
  } | null = $state(null);
  const removingSource = createConfirm<FeedSource>();
  const removingNewsletter = createConfirm<{ source: FeedSource; row: NewsletterRow }>();

  const refusal = $derived(data && data.access !== 'ok' ? ACCESS[data.access] : null);
  const connections = `${base}/settings/connections`;

  const categoryOptions: SelectOption[] = $derived([
    { value: '', label: '(none)' },
    ...(data?.categories ?? []).map((c) => ({ value: c.slug, label: c.title || c.slug })),
  ]);

  const loads = latest();

  /** Reads the labels again. The page calls it when a save changed categories. */
  export async function reload() {
    const current = loads.next();
    loading = true;
    error = '';
    try {
      const response = await getFeedSources();
      if (current()) data = response;
    } catch (e) {
      if (current()) error = failureMessage(e, 'The Gmail labels could not be loaded.');
    } finally {
      if (current()) loading = false;
    }
  }

  onMount(() => {
    void reload();
    // A scheduled run changes this behind the page, a first read above all.
    const stop = onDocumentVisible(() => void reload());
    return () => {
      stop();
      loads.dispose();
    };
  });

  /** Puts in what a change answered. A read still out is older than it. */
  function applySource(source: FeedSource) {
    if (!data) return;
    loads.invalidate();
    loading = false;
    const known = data.sources.some((s) => s.id === source.id);
    data.sources = known
      ? data.sources.map((s) => (s.id === source.id ? source : s))
      : [...data.sources, source];
  }

  function categoryTitle(slug: string | null): string {
    if (!slug) return '';
    return data?.categories.find((c) => c.slug === slug)?.title || slug;
  }

  function newsletterRows(source: FeedSource): NewsletterRow[] {
    const rows: NewsletterRow[] = [];
    for (const newsletter of source.newsletters) {
      if (newsletter.removed || newsletter.feed_id === null) continue;
      const row = rows.find((r) => r.feedId === newsletter.feed_id);
      if (row) row.newsletters.push(newsletter);
      else rows.push({ feedId: newsletter.feed_id, newsletters: [newsletter] });
    }
    return rows;
  }

  /** What tells a row from another with the same title. */
  function rowNote(row: NewsletterRow): string {
    if (row.newsletters.length > 1) return `${row.newsletters.length} newsletters, merged`;
    return matchNote(row.newsletters[0]);
  }

  function matchNote(newsletter: FeedNewsletter): string {
    return newsletter.match_text ? `Issues that contain “${newsletter.match_text}”` : '';
  }

  /** A row merged from two senders does not say which one a split would mean. */
  function splittable(row: NewsletterRow): FeedNewsletter | null {
    if (row.newsletters.length === 1) return row.newsletters[0];
    const whole = row.newsletters.filter((n) => !n.match_text);
    return whole.length === 1 ? whole[0] : null;
  }

  function mergeOptions(source: FeedSource, newsletter: FeedNewsletter): SelectOption[] {
    return newsletterRows(source)
      .filter((row) => row.feedId !== newsletter.feed_id)
      .map((row) => ({
        value: String(row.newsletters[0].id),
        label: row.newsletters[0].title,
        description: rowNote(row) || undefined,
      }));
  }

  function count(n: number, one: string, many: string): string {
    return `${n} ${n === 1 ? one : many}`;
  }

  function intervalText(minutes: number): string {
    const [n, unit] =
      minutes % 1440 === 0
        ? [minutes / 1440, 'day']
        : minutes % 60 === 0
          ? [minutes / 60, 'hour']
          : [minutes, 'minute'];
    return n === 1 ? unit : `${n} ${unit}s`;
  }

  function readingText(source: FeedSource): string {
    const every = `Checked every ${intervalText(source.poll_interval_minutes)}.`;
    return source.category ? `Category ${categoryTitle(source.category)}. ${every}` : every;
  }

  function skippedText(source: FeedSource): string {
    const { transactional, auth, unreadable } = source.skipped;
    const parts: string[] = [];
    if (transactional)
      parts.push(count(transactional, 'receipt or payment notice', 'receipts and payment notices'));
    if (auth) parts.push(count(auth, 'sign-in mail', 'sign-in mails'));
    if (unreadable) parts.push(`${unreadable} that could not be read`);
    return parts.length ? `Left out: ${parts.join(', ')}.` : '';
  }

  /** The label's own problem. One of access is the card's, and `access` says it. */
  function sourceProblem(source: FeedSource): string {
    if (!source.last_error || (source.last_error_reason ?? '') in ACCESS) return '';
    return source.last_error;
  }

  async function refresh(source: FeedSource) {
    try {
      applySource(await refreshFeedSource(source.id));
      notifySuccess(`“${source.label}” will be read within about five minutes.`);
    } catch (e) {
      notifyError(failureMessage(e));
    }
  }

  async function restore(source: FeedSource, newsletter: FeedNewsletter) {
    restoring = newsletter.id;
    try {
      applySource(await restoreNewsletter(source.id, newsletter.id));
    } catch (e) {
      notifyError(failureMessage(e));
    } finally {
      restoring = null;
    }
  }

  async function removeSource(source: FeedSource) {
    await deleteFeedSource(source.id);
    loads.invalidate();
    loading = false;
    if (data) data.sources = data.sources.filter((s) => s.id !== source.id);
    invalidateNavUnreadCounts();
  }

  async function removeRow(source: FeedSource, row: NewsletterRow) {
    applySource(await removeNewsletter(source.id, row.newsletters[0].id));
    invalidateNavUnreadCounts();
  }

  function sourceMenu(source: FeedSource): KebabItem[] {
    return [
      { label: 'Edit', onSelect: () => (sourceForm = { source }) },
      { label: 'Refresh now', disabled: !!refusal, onSelect: () => void refresh(source) },
      { label: 'Remove', danger: true, onSelect: () => removingSource.ask(source) },
    ];
  }

  function newsletterMenu(source: FeedSource, row: NewsletterRow): KebabItem[] {
    const newsletter = row.newsletters[0];
    const whole = splittable(row);
    return [
      {
        label: 'Edit',
        onSelect: () => (newsletterForm = { mode: 'edit', source, newsletter }),
      },
      {
        label: 'Split',
        disabled: !whole,
        title: whole ? undefined : 'Newsletters from different senders were merged here.',
        onSelect: () => {
          if (whole) newsletterForm = { mode: 'split', source, newsletter: whole };
        },
      },
      {
        label: 'Merge into…',
        disabled: mergeOptions(source, newsletter).length === 0,
        onSelect: () => (newsletterForm = { mode: 'merge', source, newsletter }),
      },
      {
        label: 'Remove',
        danger: true,
        onSelect: () => removingNewsletter.ask({ source, row }),
      },
    ];
  }

  function onSourceSaved(source: FeedSource) {
    applySource(source);
    sourceForm = null;
  }

  function onNewsletterSaved(source: FeedSource) {
    applySource(source);
    newsletterForm = null;
  }
</script>

<Card
  title="Newsletters from Gmail"
  description="Pick a Gmail label, and each newsletter under it becomes a feed. Changes here apply at once, without Save."
>
  {#snippet actions()}
    {#if refusal}
      <Button variant="pill" size="sm" href={connections}>{refusal.link}</Button>
    {:else if data}
      <Button variant="pill" size="sm" onclick={() => (sourceForm = { source: null })}>
        + Add a label
      </Button>
    {/if}
  {/snippet}
  <LoadState scope="card" {loading} {error} hasData={!!data} onRetry={reload}>
    {#if data}
      {#if data.sources.length === 0}
        <EmptyState size="sm">
          {#if refusal}{refusal.problem}{:else}No labels added yet. In Gmail, put the newsletters
            you want to read here under a label of their own. A Gmail filter can do that.{/if}
        </EmptyState>
      {:else if refusal}
        <Alert appearance="inline" variant="warn">
          {refusal.problem} Until then nothing new is read. The issues you have stay.
        </Alert>
      {/if}
      {#each data.sources as source (source.id)}
        {@render sourceBlock(source)}
      {/each}
    {/if}
  </LoadState>
</Card>

{#snippet sourceBlock(source: FeedSource)}
  {@const rows = newsletterRows(source)}
  {@const removed = source.newsletters.filter((n) => n.removed)}
  {@const problem = sourceProblem(source)}
  {@const skipped = skippedText(source)}
  <Card variant="inset" padding="sm" aria-label={source.label}>
    <div class="source-head">
      <div class="source-title">
        <h3 class="title-section">{source.label}</h3>
        <p class="caption">
          {readingText(source)}
          {#if source.last_fetched_at}Last read <Timestamp
              value={source.last_fetched_at}
              format="relative"
            />.{:else}Not read yet.{/if}
        </p>
        {#if skipped}<p class="caption">{skipped}</p>{/if}
      </div>
      <KebabMenu items={sourceMenu(source)} ariaLabel="Actions for the label {source.label}" />
    </div>
    {#if problem}
      <Alert appearance="inline" variant="danger">
        {problem}
        {#if source.last_error_reason === 'label_not_found'}
          If you deleted it, remove it here too, or make it again in Gmail.
        {/if}
      </Alert>
    {:else if source.last_throttled_at}
      <p class="caption">Gmail asked for fewer requests, so the next read waits a little longer.</p>
    {/if}
    {#if rows.length}
      <div class="newsletters">
        <DataTable
          {columns}
          {rows}
          rowKey={(row) => row.feedId}
          label="Newsletters under {source.label}"
          flush
          cards
        >
          {#snippet cell(row, column)}
            {#if column.key === 'title'}
              <div class="newsletter-title" title={row.newsletters[0].title}>
                {row.newsletters[0].title}
              </div>
              {#if rowNote(row)}<div class="caption">{rowNote(row)}</div>{/if}
            {:else if column.key === 'last_issue'}
              <span class="card-only">{'Last issue '}</span><Timestamp
                value={row.newsletters[0].last_issue_at}
                empty="none"
              />
            {:else if column.key === 'actions'}<KebabMenu
                items={newsletterMenu(source, row)}
                ariaLabel="Actions for {row.newsletters[0].title}"
              />{:else}{column.value(row)}{/if}
          {/snippet}
        </DataTable>
      </div>
    {:else if !source.last_fetched_at && !refusal && !problem}
      <EmptyState size="sm">
        The first read is within about five minutes. It takes in the last 30 days, up to 100 mails.
      </EmptyState>
    {:else}
      <EmptyState size="sm">
        No newsletters {removed.length ? 'left' : 'yet'}. A new one appears here with its first mail
        under this label.
      </EmptyState>
    {/if}
    {#if removed.length}
      <Disclosure summary="Removed ({removed.length})">
        <p class="caption">
          Their new issues are left out. A restored newsletter starts empty and fills with the
          issues that arrive from then on.
        </p>
        <ul class="divided-list">
          {#each removed as newsletter (newsletter.id)}
            <li class="removed">
              <div class="removed-title">
                {newsletter.title}
                {#if matchNote(newsletter)}<div class="caption">{matchNote(newsletter)}</div>{/if}
              </div>
              <Button
                variant="secondary"
                size="sm"
                loading={restoring === newsletter.id}
                loadingLabel="Restoring…"
                disabled={restoring !== null}
                ariaLabel="Restore {newsletter.title}"
                onclick={() => restore(source, newsletter)}>Restore</Button
              >
            </li>
          {/each}
        </ul>
      </Disclosure>
    {/if}
  </Card>
{/snippet}

{#if sourceForm}
  <FeedSourceModal
    source={sourceForm.source}
    addedLabelIds={(data?.sources ?? []).flatMap((s) => s.label_id ?? [])}
    {categoryOptions}
    onSaved={onSourceSaved}
    onCancel={() => (sourceForm = null)}
  />
{/if}

{#if newsletterForm}
  <FeedNewsletterModal
    mode={newsletterForm.mode}
    sourceId={newsletterForm.source.id}
    newsletter={newsletterForm.newsletter}
    mergeOptions={mergeOptions(newsletterForm.source, newsletterForm.newsletter)}
    {categoryOptions}
    onSaved={onNewsletterSaved}
    onCancel={() => (newsletterForm = null)}
  />
{/if}

<ConfirmDialog
  bind:open={removingSource.open}
  title="Remove label"
  message="Are you sure you want to remove “{removingSource.target
    ?.label}”? Its newsletters are deleted here with every stored issue, starred ones too. The mail stays in Gmail."
  confirmLabel="Remove"
  busyLabel="Removing…"
  onConfirm={() => removingSource.target && removeSource(removingSource.target)}
/>

<ConfirmDialog
  bind:open={removingNewsletter.open}
  title="Remove newsletter"
  message="Are you sure you want to remove “{removingNewsletter.target?.row.newsletters[0]
    .title}”? Its stored issues are deleted, starred ones too. New issues will no longer appear here. You will still get them by mail."
  confirmLabel="Remove"
  busyLabel="Removing…"
  onConfirm={() => {
    const target = removingNewsletter.target;
    if (target) return removeRow(target.source, target.row);
  }}
/>

<style>
  .source-head,
  .removed {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--space-3);
  }

  .source-title,
  .removed-title {
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .removed-title {
    color: var(--text-muted);
    font-size: var(--text-sm);
  }

  /* Two lines, then an ellipsis: a mail's own title can be a sentence. */
  .newsletter-title {
    display: -webkit-box;
    -webkit-line-clamp: 2;
    line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
    overflow-wrap: anywhere;
  }

  .newsletters :global(td.newsletter-fact) {
    overflow: hidden;
    text-overflow: ellipsis;
  }

  /* As cards, the date and the category share the line under the title, the
     category last since it can be empty. The title takes the first line but for
     the menu, or a short date would move up beside it. */
  @container (max-width: 40rem) {
    .newsletters :global(td.cell-primary) {
      flex-basis: calc(100% - 3rem);
    }
    .newsletters :global(td.newsletter-fact) {
      flex: 0 1 auto;
      color: var(--text-muted);
      font-size: var(--text-xs);
    }
    .newsletters :global(td.newsletter-category) {
      order: 1;
    }
  }
</style>
