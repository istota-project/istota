<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    addFeedAddress,
    deleteFeedSource,
    getFeedSources,
    refreshFeedSource,
    removeMailFeed,
    restoreMailFeed,
    revokeFeedAddress,
    type FeedAddress,
    type MailFeed,
    type FeedSource,
    type FeedSourcesResponse,
  } from '$lib/api';
  import MailFeedModal, { type MailFeedMode } from '$lib/components/MailFeedModal.svelte';
  import FeedSourceModal from '$lib/components/FeedSourceModal.svelte';
  import FirstLine from '$lib/components/workspace/FirstLine.svelte';
  import {
    addProblem,
    groupingText,
    intervalText,
    isBlocked,
    KIND,
    kindProblem,
    KINDS,
    leftOutText,
    sourceProblem,
    type Problem,
    type SourceKind,
  } from '$lib/feeds/mailSources';
  import { invalidateNavUnreadCounts } from '$lib/stores/navUnread';
  import {
    Alert,
    Button,
    Card,
    ConfirmDialog,
    CopyField,
    DataTable,
    Disclosure,
    EmptyState,
    KebabMenu,
    LoadState,
    Menu,
    Modal,
    Timestamp,
    type DataTableColumn,
    type KebabItem,
    type MenuItem,
    type SelectOption,
  } from '@minot/ui';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { failureMessage } from '@minot/ui/ui/failure';
  import { latest } from '@minot/ui/ui/latest';
  import { onDocumentVisible } from '@minot/ui/ui/visibility';
  import SourceAddresses from './SourceAddresses.svelte';

  /**
   * The mail that is read into feeds: Gmail labels, addresses of Istota's and
   * folders of connected mail accounts. Everything here acts at once through its
   * own routes, so it is no part of the page's draft and its Save.
   */

  /** One feed: what was merged into it is one row. */
  interface MailFeedRow {
    feedId: number;
    feeds: MailFeed[];
  }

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
      class: 'truncate mail-feed-fact mail-feed-category',
    },
    {
      key: 'last_post',
      label: 'Last post',
      value: (row) => row.feeds[0].last_post_at,
      width: '8rem',
      class: 'truncate mail-feed-fact',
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

  /** The source an address is being made for. */
  let addressing: number | null = $state(null);
  /** An address just made, to copy. `another` is one beside those it has. */
  let made: { address: string; another: boolean } | null = $state(null);

  let sourceForm: { kind: SourceKind; source: FeedSource | null } | null = $state(null);
  let mailFeedForm: {
    mode: MailFeedMode;
    source: FeedSource;
    mailFeed: MailFeed;
  } | null = $state(null);
  const removingSource = createConfirm<FeedSource>();
  const removingMailFeed = createConfirm<{ source: FeedSource; row: MailFeedRow }>();
  const turningOff = createConfirm<{ source: FeedSource; address: FeedAddress }>();

  const groups = $derived.by(() => {
    const page = data;
    if (!page) return [];
    return KINDS.map((kind) => ({
      kind,
      problem: kindProblem(kind, page),
      sources: page.sources.filter((source) => source.kind === kind),
    })).filter((group) => group.sources.length);
  });
  const ways = $derived.by(() => {
    const page = data;
    return page ? KINDS.map((kind) => ({ kind, problem: addProblem(kind, page) })) : [];
  });
  const addMenu: MenuItem[] = $derived(
    ways.map(({ kind, problem }) => {
      if (!problem) return { label: KIND[kind].add, onSelect: () => add(kind) };
      return {
        label: KIND[kind].add,
        ariaLabel: `${KIND[kind].add}: ${problem.fix?.label ?? 'turned off on this server'}`,
        title: problem.text,
        ...(problem.fix ? { href: `${base}${problem.fix.path}` } : { disabled: true }),
        trailing: { gmail: gmailNote, alias: aliasNote, imap: imapNote }[kind],
      };
    }),
  );

  const categoryOptions: SelectOption[] = $derived([
    { value: '', label: '(none)' },
    ...(data?.categories ?? []).map((c) => ({ value: c.slug, label: c.title || c.slug })),
  ]);

  const loads = latest();

  /** Reads the sources again. The page calls it when a save changed categories. */
  export async function reload() {
    const current = loads.next();
    loading = true;
    error = '';
    try {
      const response = await getFeedSources();
      if (current()) data = response;
    } catch (e) {
      if (current()) error = failureMessage(e, 'Your mail sources could not be loaded.');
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

  function add(kind: SourceKind) {
    sourceForm = { kind, source: null };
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

  async function addAddress(source: FeedSource) {
    if (addressing !== null) return;
    addressing = source.id;
    try {
      const changed = await addFeedAddress(source.id);
      applySource(changed);
      showMade(changed, source);
    } catch (e) {
      notifyError(failureMessage(e));
    } finally {
      addressing = null;
    }
  }

  /** Offers the address a change made, which the answer lists with the others. */
  function showMade(changed: FeedSource, before: FeedSource | null) {
    const known = (before?.addresses ?? []).map((address) => address.id);
    const address = changed.addresses.find((a) => !known.includes(a.id));
    if (!address) return;
    const another = (before?.addresses ?? []).some((a) => a.status !== 'revoked');
    made = { address: address.address, another };
  }

  async function turnOff(source: FeedSource, address: FeedAddress) {
    applySource(await revokeFeedAddress(source.id, address.id));
  }

  /** The newest address with mail filed for the user, while there is a card to read it on. */
  function firstHeld(source: FeedSource): FeedAddress | undefined {
    if (data?.aliases !== 'ok') return undefined;
    return source.addresses.find((address) => address.held);
  }

  function sourceMenu(source: FeedSource, page: FeedSourcesResponse): KebabItem[] {
    const edit = { kind: source.kind, source };
    return [
      { label: 'Edit', onSelect: () => (sourceForm = edit) },
      source.kind === 'alias'
        ? {
            label: 'New address',
            disabled: page.aliases !== 'ok' || addressing !== null,
            onSelect: () => void addAddress(source),
          }
        : {
            label: 'Refresh now',
            disabled: isBlocked(source, page),
            onSelect: () => void refresh(source),
          },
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
    const added = !sourceForm?.source;
    applySource(source);
    sourceForm = null;
    if (added) showMade(source, null);
  }

  function onMailFeedSaved(source: FeedSource) {
    applySource(source);
    mailFeedForm = null;
  }
</script>

{#snippet note(kind: SourceKind)}
  {@const problem = ways.find((way) => way.kind === kind)?.problem}
  <span class="caption">{problem?.fix?.label ?? 'Turned off'}</span>
{/snippet}
{#snippet gmailNote()}{@render note('gmail')}{/snippet}
{#snippet aliasNote()}{@render note('alias')}{/snippet}
{#snippet imapNote()}{@render note('imap')}{/snippet}

{#snippet problemAlert(problem: Problem, variant: 'warn' | 'danger', after = '')}
  {#snippet fix()}
    <Button variant="secondary" size="sm" href="{base}{problem.fix?.path}"
      >{problem.fix?.label}</Button
    >
  {/snippet}
  <Alert appearance="inline" {variant} actions={problem.fix ? fix : undefined}>
    {problem.text}{after}
  </Alert>
{/snippet}

<Card
  title="Mail"
  description="Read newsletters, bug reports and other mail here as feeds. Changes here apply at once, without Save."
>
  {#snippet actions()}
    {#if data?.sources.length}
      <Menu items={addMenu} label="Add mail">
        {#snippet trigger(props)}
          <Button {...props} variant="pill" size="sm">+ Add mail</Button>
        {/snippet}
      </Menu>
    {/if}
  {/snippet}
  <LoadState scope="card" {loading} {error} hasData={!!data} onRetry={reload}>
    {#if data}
      {#if data.sources.length === 0}
        <ul class="divided-list" aria-label="Ways to add mail">
          {#each ways as { kind, problem } (kind)}
            <li class="split">
              <div class="split-text">
                <h3 class="title-section">{KIND[kind].add}</h3>
                <p class="caption">{problem ? problem.text : KIND[kind].about}</p>
              </div>
              {#if !problem}
                <Button
                  variant="secondary"
                  size="sm"
                  ariaLabel="Add: {KIND[kind].add}"
                  onclick={() => add(kind)}>Add</Button
                >
              {:else if problem.fix}
                <Button variant="secondary" size="sm" href="{base}{problem.fix.path}"
                  >{problem.fix.label}</Button
                >
              {/if}
            </li>
          {/each}
        </ul>
      {/if}
      {#each groups as group (group.kind)}
        <section class="group" aria-label={KIND[group.kind].heading}>
          <h3 class="micro-label">{KIND[group.kind].heading}</h3>
          {#if group.problem}
            {@render problemAlert(
              group.problem,
              'warn',
              ' Until then nothing new is read. The posts you have stay.',
            )}
          {/if}
          {#each group.sources as source (source.id)}
            {@render sourceBlock(source, data)}
          {/each}
        </section>
      {/each}
    {/if}
  </LoadState>
</Card>

{#snippet sourceBlock(source: FeedSource, page: FeedSourcesResponse)}
  {@const rows = mailFeedRows(source)}
  {@const removed = source.feeds.filter((n) => n.removed)}
  {@const problem = sourceProblem(source, page)}
  {@const leftOut = leftOutText(source)}
  {@const words = KIND[source.kind]}
  <Card variant="inset" padding="sm" aria-label={source.label}>
    <div class="split">
      <h4 class="title-section split-text">{source.label}</h4>
      <FirstLine>
        <KebabMenu
          items={sourceMenu(source, page)}
          ariaLabel="Actions for the {words.noun} {source.label}"
        />
      </FirstLine>
    </div>
    {#if source.kind === 'alias'}
      <SourceAddresses
        {source}
        available={page.aliases === 'ok'}
        adding={addressing === source.id}
        onAdd={() => void addAddress(source)}
        onTurnOff={(address) => turningOff.ask({ source, address })}
      />
    {/if}
    <dl class="kv-stacked facts">
      {#if source.account}
        <div>
          <dt>Account</dt>
          <dd title={source.account.address}>{source.account.label}</dd>
        </div>
      {/if}
      <div>
        <dt>Feeds</dt>
        <dd>{groupingText(source)}</dd>
      </div>
      <div>
        <dt>Category</dt>
        <dd>{categoryTitle(source.category) || 'None'}</dd>
      </div>
      {#if source.kind !== 'alias'}
        <div>
          <dt>Checked</dt>
          <dd>{intervalText(source.poll_interval_minutes)}</dd>
        </div>
        <div>
          <dt>Last read</dt>
          <dd><Timestamp value={source.last_fetched_at} format="relative" empty="Not yet" /></dd>
        </div>
      {/if}
      {#if leftOut}
        <div>
          <dt>Left out</dt>
          <dd>{leftOut}</dd>
        </div>
      {/if}
    </dl>
    {#if problem}
      {@render problemAlert(problem, problem.fix ? 'warn' : 'danger')}
    {:else if source.last_throttled_at}
      <p class="caption">
        {source.kind === 'gmail' ? 'Gmail' : 'The mail server'} asked for fewer requests, so the next
        read waits a little longer.
      </p>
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
    {:else if removed.length}
      <EmptyState size="sm">
        {#if source.group_by === 'label'}
          No feed left. Restore it below to read the mail of this {words.noun} again.
        {:else}
          No feeds left. One appears here with the first mail of a new sender.
        {/if}
      </EmptyState>
    {:else if source.kind === 'alias'}
      {@const held = firstHeld(source)}
      {#if held}
        <EmptyState
          size="sm"
          actionLabel="Open held mail"
          actionHref="{base}/settings/email?alias={held.id}"
        >
          No feeds yet. A sender may be waiting for you to confirm the subscription.
        </EmptyState>
      {:else if page.aliases === 'ok' && source.addresses.some((a) => a.status !== 'revoked')}
        <EmptyState size="sm">
          Give this address out where you want to subscribe. A feed appears here with its first
          mail. If a confirmation mail comes first, you get a notification with the link.
        </EmptyState>
      {/if}
    {:else if problem || isBlocked(source, page)}
      <!-- What is wrong has been said; no feed appears until it is put right. -->
    {:else if !source.last_fetched_at}
      <EmptyState size="sm">
        The first read is within about five minutes. It takes in the last 30 days, up to 100 mails.
      </EmptyState>
    {:else}
      <EmptyState size="sm">
        No feeds yet. One appears here with the first mail in this {words.noun}.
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
            <li class="split">
              <div class="split-text description">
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
    kind={sourceForm.kind}
    source={sourceForm.source}
    addedLabelIds={(data?.sources ?? []).flatMap((s) => s.label_id ?? [])}
    accounts={data?.mail_accounts ?? []}
    {categoryOptions}
    onSaved={onSourceSaved}
    onCancel={() => (sourceForm = null)}
  />
{/if}

{#if made}
  <Modal
    open
    title="Your new address"
    width="30rem"
    onOpenChange={(next) => !next && (made = null)}
  >
    <CopyField
      label="Address"
      value={made.address}
      monospace
      description={made.another
        ? 'Move your subscriptions to it, then turn the old one off. Both work until then.'
        : 'Give it out where you want to subscribe. A feed appears with its first mail.'}
    />
    {#snippet footer()}
      <Button variant="primary" size="sm" onclick={() => (made = null)}>Done</Button>
    {/snippet}
  </Modal>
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
  title="Remove {removingSource.target ? KIND[removingSource.target.kind].noun : ''}"
  message="Are you sure you want to remove “{removingSource.target
    ?.label}”? Its feeds are deleted here with every post, starred ones too. {removingSource.target
    ? KIND[removingSource.target.kind].onRemove
    : ''}"
  confirmLabel="Remove"
  busyLabel="Removing…"
  onConfirm={() => removingSource.target && removeSource(removingSource.target)}
/>

<ConfirmDialog
  bind:open={removingMailFeed.open}
  title="Remove feed"
  message="Are you sure you want to remove “{removingMailFeed.target?.row.feeds[0]
    .title}”? Its posts are deleted, starred ones too. New mail for it will no longer appear here. {removingMailFeed.target
    ? KIND[removingMailFeed.target.source.kind].onRemoveFeed
    : ''}"
  confirmLabel="Remove"
  busyLabel="Removing…"
  onConfirm={() => {
    const target = removingMailFeed.target;
    if (target) return removeRow(target.source, target.row);
  }}
/>

<ConfirmDialog
  bind:open={turningOff.open}
  title="Turn off address"
  message="Mail to {turningOff.target?.address
    .address} is thrown away from then on, so move its subscriptions first. Its feeds and their posts stay."
  confirmLabel="Turn off"
  busyLabel="Turning off…"
  onConfirm={() => {
    const target = turningOff.target;
    if (target) return turnOff(target.source, target.address);
  }}
/>

<style>
  p,
  h3,
  h4 {
    margin: 0;
  }

  .group {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }

  .split {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: var(--space-3);
  }

  .split-text {
    min-width: 0;
    overflow-wrap: anywhere;
  }

  /* auto-fill, so the same fact stands in the same column in every source. */
  .facts {
    grid-template-columns: repeat(auto-fill, minmax(min(8rem, 100%), 1fr));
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
