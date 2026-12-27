<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    deleteFeedSource,
    getFeedSources,
    refreshFeedSource,
    removeMailFeed,
    restoreMailFeed,
    type MailFeed,
    type FeedSource,
    type FeedSourcesResponse,
    type GmailAccess,
  } from '$lib/api';
  import MailFeedModal, { type MailFeedMode } from '$lib/components/MailFeedModal.svelte';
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

  /** One feed: what was merged into it is one row. */
  interface MailFeedRow {
    feedId: number;
    feeds: MailFeed[];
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

  const columns: DataTableColumn<MailFeedRow>[] = [
    {
      key: 'title',
      label: 'Feed',
      value: (row) => row.feeds[0].title,
      grow: true,
      primary: true,
    },
    {
      key: 'category',
      label: 'Category',
      value: (row) => categoryTitle(row.feeds[0].category),
      width: '9rem',
      class: 'mail-feed-fact mail-feed-category',
    },
    {
      key: 'last_post',
      label: 'Last post',
      value: (row) => row.feeds[0].last_post_at,
      width: '8rem',
      class: 'mail-feed-fact',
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
  let mailFeedForm: {
    mode: MailFeedMode;
    source: FeedSource;
    mailFeed: MailFeed;
  } | null = $state(null);
  const removingSource = createConfirm<FeedSource>();
  const removingMailFeed = createConfirm<{ source: FeedSource; row: MailFeedRow }>();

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

  function mailFeedRows(source: FeedSource): MailFeedRow[] {
    const rows: MailFeedRow[] = [];
    for (const mailFeed of source.feeds) {
      if (mailFeed.removed || mailFeed.feed_id === null) continue;
      const row = rows.find((r) => r.feedId === mailFeed.feed_id);
      if (row) row.feeds.push(mailFeed);
      else rows.push({ feedId: mailFeed.feed_id, feeds: [mailFeed] });
    }
    return rows;
  }

  /** What tells a row from another with the same title. */
  function rowNote(row: MailFeedRow): string {
    if (row.feeds.length > 1) return `${row.feeds.length} feeds, merged`;
    return matchNote(row.feeds[0]);
  }

  function matchNote(mailFeed: MailFeed): string {
    return mailFeed.match_text ? `Mail that contains “${mailFeed.match_text}”` : '';
  }

  /** A row merged from two senders does not say which one a split would mean. */
  function splittable(row: MailFeedRow): MailFeed | null {
    if (row.feeds.length === 1) return row.feeds[0];
    const whole = row.feeds.filter((n) => !n.match_text);
    return whole.length === 1 ? whole[0] : null;
  }

  function mergeOptions(source: FeedSource, mailFeed: MailFeed): SelectOption[] {
    return mailFeedRows(source)
      .filter((row) => row.feedId !== mailFeed.feed_id)
      .map((row) => ({
        value: String(row.feeds[0].id),
        label: row.feeds[0].title,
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
    const parts = [every];
    if (source.category) parts.unshift(`Category ${categoryTitle(source.category)}.`);
    if (source.group_by === 'label') parts.unshift('One feed for the whole label.');
    return parts.join(' ');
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

  async function restore(source: FeedSource, mailFeed: MailFeed) {
    restoring = mailFeed.id;
    try {
      applySource(await restoreMailFeed(source.id, mailFeed.id));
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

  async function removeRow(source: FeedSource, row: MailFeedRow) {
    applySource(await removeMailFeed(source.id, row.feeds[0].id));
    invalidateNavUnreadCounts();
  }

  function sourceMenu(source: FeedSource): KebabItem[] {
    return [
      { label: 'Edit', onSelect: () => (sourceForm = { source }) },
      { label: 'Refresh now', disabled: !!refusal, onSelect: () => void refresh(source) },
      { label: 'Remove', danger: true, onSelect: () => removingSource.ask(source) },
    ];
  }

  function mailFeedMenu(source: FeedSource, row: MailFeedRow): KebabItem[] {
    const mailFeed = row.feeds[0];
    const whole = splittable(row);
    return [
      {
        label: 'Edit',
        onSelect: () => (mailFeedForm = { mode: 'edit', source, mailFeed }),
      },
      {
        label: 'Split',
        disabled: !whole,
        title: whole ? undefined : 'Feeds from different senders were merged here.',
        onSelect: () => {
          if (whole) mailFeedForm = { mode: 'split', source, mailFeed: whole };
        },
      },
      {
        label: 'Merge into…',
        disabled: mergeOptions(source, mailFeed).length === 0,
        onSelect: () => (mailFeedForm = { mode: 'merge', source, mailFeed }),
      },
      {
        label: 'Remove',
        danger: true,
        onSelect: () => removingMailFeed.ask({ source, row }),
      },
    ];
  }

  function onSourceSaved(source: FeedSource) {
    applySource(source);
    sourceForm = null;
  }

  function onMailFeedSaved(source: FeedSource) {
    applySource(source);
    mailFeedForm = null;
  }
</script>

<Card
  title="Gmail labels"
  description="Read the mail under a Gmail label here as feeds: newsletters, bug reports, notices from a service. Changes here apply at once, without Save."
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
          {#if refusal}{refusal.problem}{:else}No labels added yet. In Gmail, put the mail you want
            to read here under a label of its own. A Gmail filter can do that.{/if}
        </EmptyState>
      {:else if refusal}
        <Alert appearance="inline" variant="warn">
          {refusal.problem} Until then nothing new is read. The posts you have stay.
        </Alert>
      {/if}
      {#each data.sources as source (source.id)}
        {@render sourceBlock(source)}
      {/each}
    {/if}
  </LoadState>
</Card>

{#snippet sourceBlock(source: FeedSource)}
  {@const rows = mailFeedRows(source)}
  {@const removed = source.feeds.filter((n) => n.removed)}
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
      <div class="mail-feeds">
        <DataTable
          {columns}
          {rows}
          rowKey={(row) => row.feedId}
          label="Feeds from {source.label}"
          flush
          cards
        >
          {#snippet cell(row, column)}
            {#if column.key === 'title'}
              <div class="mail-feed-title" title={row.feeds[0].title}>
                {row.feeds[0].title}
              </div>
              {#if rowNote(row)}<div class="caption">{rowNote(row)}</div>{/if}
            {:else if column.key === 'actions'}
              <KebabMenu
                items={mailFeedMenu(source, row)}
                ariaLabel="Actions for {row.feeds[0].title}"
              />
            {:else if column.key === 'last_post'}
              <span class="caption"
                ><span class="card-only">{'Last post '}</span><Timestamp
                  value={row.feeds[0].last_post_at}
                  empty="none"
                /></span
              >
            {:else}<span class="caption">{column.value(row)}</span>{/if}
          {/snippet}
        </DataTable>
      </div>
    {:else if !source.last_fetched_at && !refusal && !problem}
      <EmptyState size="sm">
        The first read is within about five minutes. It takes in the last 30 days, up to 100 mails.
      </EmptyState>
    {:else}
      <EmptyState size="sm">
        {#if removed.length && source.group_by === 'label'}
          No feed left. Restore it below to read this label's mail again.
        {:else}
          No feeds {removed.length ? 'left' : 'yet'}. One appears here with its first mail under
          this label.
        {/if}
      </EmptyState>
    {/if}
    {#if removed.length}
      <Disclosure summary="Removed ({removed.length})">
        <p class="caption">
          Their new mail is left out. A restored feed starts empty and fills with the mail that
          arrives from then on.
        </p>
        <ul class="divided-list">
          {#each removed as mailFeed (mailFeed.id)}
            <li class="removed">
              <div class="removed-title description">
                {mailFeed.title}
                {#if matchNote(mailFeed)}<div class="caption">{matchNote(mailFeed)}</div>{/if}
              </div>
              <Button
                variant="secondary"
                size="sm"
                loading={restoring === mailFeed.id}
                loadingLabel="Restoring…"
                disabled={restoring !== null}
                ariaLabel="Restore {mailFeed.title}"
                onclick={() => restore(source, mailFeed)}>Restore</Button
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

{#if mailFeedForm}
  <MailFeedModal
    mode={mailFeedForm.mode}
    sourceId={mailFeedForm.source.id}
    mailFeed={mailFeedForm.mailFeed}
    mergeOptions={mergeOptions(mailFeedForm.source, mailFeedForm.mailFeed)}
    {categoryOptions}
    onSaved={onMailFeedSaved}
    onCancel={() => (mailFeedForm = null)}
  />
{/if}

<ConfirmDialog
  bind:open={removingSource.open}
  title="Remove label"
  message="Are you sure you want to remove “{removingSource.target
    ?.label}”? Its feeds are deleted here with every post, starred ones too. The mail stays in Gmail."
  confirmLabel="Remove"
  busyLabel="Removing…"
  onConfirm={() => removingSource.target && removeSource(removingSource.target)}
/>

<ConfirmDialog
  bind:open={removingMailFeed.open}
  title="Remove feed"
  message="Are you sure you want to remove “{removingMailFeed.target?.row.feeds[0]
    .title}”? Its posts are deleted, starred ones too. New mail for it will no longer appear here. It still arrives in Gmail."
  confirmLabel="Remove"
  busyLabel="Removing…"
  onConfirm={() => {
    const target = removingMailFeed.target;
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

  /* Two lines, then an ellipsis: a mail's own title can be a sentence. */
  .mail-feed-title {
    display: -webkit-box;
    -webkit-line-clamp: 2;
    line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
    overflow-wrap: anywhere;
  }

  .mail-feeds :global(td.mail-feed-fact) {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  /* As cards, the date and the category share the line under the title, the
     category last since it can be empty. The title takes the first line but for
     the menu, or a short date would move up beside it. */
  @container (max-width: 40rem) {
    .mail-feeds :global(td.cell-primary) {
      flex-basis: calc(100% - 3rem);
    }
    .mail-feeds :global(td.mail-feed-fact) {
      flex: 0 1 auto;
    }
    .mail-feeds :global(td.mail-feed-category) {
      order: 1;
    }
  }
</style>
