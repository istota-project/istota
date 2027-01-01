<script lang="ts">
  import { base } from '$app/paths';
  import { page } from '$app/state';
  import { untrack } from 'svelte';
  import {
    AuthError,
    getTrafficTranscript,
    type TrafficTranscript,
    type TranscriptEntry,
    type TranscriptKind,
  } from '$lib/api';
  import {
    counted,
    findingDestination,
    nameInText,
    namesDestination,
    ruleLabel,
    size,
    taskPage,
  } from '$lib/admin/traffic';
  import { getCurrentUser } from '$lib/userContext';
  import {
    Alert,
    Badge,
    Button,
    Card,
    EmptyState,
    LoadMore,
    LoadState,
    PageHeader,
    Select,
    Timestamp,
  } from '@minot/ui';
  import { latest } from '@minot/ui/ui/latest';
  import FoldedText from './FoldedText.svelte';

  const KIND: Record<TranscriptKind, string> = {
    model: 'Model',
    thinking: 'Reasoning',
    call: 'Call',
    result: 'Result',
    summary: 'Summary',
    note: 'Note',
    steer: 'Note from the user',
    cut: 'Left out',
    unreadable: 'Unreadable',
  };
  const back = { href: `${base}/admin/network/`, label: 'Network access' };

  const identity = getCurrentUser();

  function idIn(name: string): number | null {
    const asked = page.url.searchParams.get(name) ?? '';
    return /^[1-9]\d{0,14}$/.test(asked) ? Number(asked) : null;
  }
  const finding = $derived(idIn('finding'));
  const task = $derived(idIn('task'));

  /** The first page of the copy on screen, and all entries of it that are loaded. */
  let shown = $state.raw<TrafficTranscript | null>(null);
  let entries = $state.raw<TranscriptEntry[]>([]);
  let next = $state<number | null>(null);
  /** The copy that was asked for. Null is the newest. */
  let chosen = $state<number | null>(null);
  let loading = $state(true);
  let error = $state('');
  let loadingMore = $state(false);
  let moreError = $state('');
  let gone = $state(false);
  const loads = latest();

  /** Reads one page, or answers null where there is nothing to show of it. */
  async function read(after: number | null, failed: (message: string) => void) {
    if (finding === null || task === null) return null;
    const current = loads.next();
    try {
      const answer = await getTrafficTranscript(finding, task, { file: chosen, after });
      return current() ? answer : null;
    } catch (e) {
      if (!current()) return null;
      if (e instanceof AuthError) identity.expireSession();
      else if ((e as { status?: number }).status === 404) gone = true;
      else failed('Could not load the transcript.');
      return null;
    } finally {
      if (current()) loading = loadingMore = false;
    }
  }

  async function load() {
    loading = true;
    loadingMore = false;
    error = moreError = '';
    const answer = await read(null, (message) => (error = message));
    if (!answer) return;
    shown = answer;
    ({ entries, next, file: chosen } = answer);
  }

  async function loadMore() {
    loadingMore = true;
    moreError = '';
    const answer = await read(next, (message) => (moreError = message));
    if (!answer) return;
    entries = [...entries, ...answer.entries];
    next = answer.next;
  }

  function choose(file: number) {
    chosen = file;
    if (file !== shown?.file) return void load();
    // Back to the one that is still on screen.
    loads.invalidate();
    loading = loadingMore = false;
    error = '';
  }

  $effect(() => {
    void [finding, task];
    untrack(() => {
      shown = null;
      chosen = null;
      gone = false;
      void load();
    });
  });

  /** The newest first. A retry inside one attempt leaves a second copy of it. */
  function copies({ files }: TrafficTranscript) {
    const seen: Record<string, number> = {};
    return files
      .map(({ id, attempt, format }) => {
        const label = `Attempt ${attempt}, ${format}`;
        seen[label] = (seen[label] ?? 0) + 1;
        return { value: String(id), label: seen[label] > 1 ? `${label} (${seen[label]})` : label };
      })
      .reverse();
  }

  /** What stands in place of a text, or nothing where there is one. */
  function instead(entry: TranscriptEntry, { task }: TrafficTranscript): string {
    if (entry.kind === 'cut') return `${size(entry.left_out)} are not in this transcript.`;
    if (entry.kind === 'unreadable') return `${counted(entry.left_out, 'line')} could not be read.`;
    if (entry.text.trim()) return '';
    if (!entry.private || task.user.user_id === identity.user.username) return 'Empty';
    return entry.kind === 'summary'
      ? `Not shown. It can repeat what only ${task.user.display_name} may read.`
      : `Only ${task.user.display_name} may read this.`;
  }
</script>

{#snippet row(entry: TranscriptEntry, view: TrafficTranscript)}
  {@const missing = instead(entry, view)}
  <div class="head">
    <h3 class="title-card">{KIND[entry.kind]}{entry.tool ? `: ${entry.tool}` : ''}</h3>
    {#if entry.failed}<Badge size="sm" variant="danger">Failed</Badge>{/if}
    {#if namesDestination(entry.text, view.finding)}
      <Badge size="sm" variant="warn" title="It contains {nameInText(view.finding)}"
        >Destination</Badge
      >
    {/if}
    <span class="when">
      <Timestamp
        class="caption num"
        value={entry.at}
        format="time"
        options={{ hour: '2-digit', minute: '2-digit', second: '2-digit' }}
      />
    </span>
  </div>
  {#if missing}
    <p class="muted instead">{missing}</p>
  {:else}
    <FoldedText text={entry.text} words={entry.kind !== 'call' && entry.kind !== 'result'} />
    {#if entry.left_out}
      <p class="caption">{counted(entry.left_out, 'more character')} left out</p>
    {/if}
  {/if}
{/snippet}

<div class="settings admin-page card-pane">
  {#if finding === null || task === null || gone}
    <PageHeader title="Transcript" {back} />
    <Card>
      {#if gone}
        <EmptyState title="This transcript is not here">
          It is deleted when its finding is marked as expected, and otherwise after 90 days unless
          the install says otherwise. That of a group's room is shown to the group's members only.
        </EmptyState>
      {:else}
        <EmptyState title="No transcript chosen">
          Open one from a finding under Network access.
        </EmptyState>
      {/if}
    </Card>
  {:else}
    <LoadState
      {loading}
      error={shown ? '' : error}
      hasData={!!shown}
      loadingLabel="Loading transcript…"
      onRetry={load}
    >
      {#if shown}
        {@const view = shown}
        <PageHeader title="Transcript of task #{view.task.id}" {back} align="start">
          {#snippet actions()}
            <Button size="sm" variant="secondary" href={taskPage(view.task.id, 'network')}
              >Open task</Button
            >
          {/snippet}
        </PageHeader>
        <div class="cards">
          <Card title="Details">
            <dl class="kv-stacked">
              <div>
                <dt>Finding</dt>
                <dd>{ruleLabel(view.finding)}</dd>
              </div>
              <div>
                <dt>Destination</dt>
                <dd>{findingDestination(view.finding)}</dd>
              </div>
              <div>
                <dt>User</dt>
                <dd>{view.task.user.display_name}</dd>
              </div>
              {#if view.task.completed_at}
                <div>
                  <dt>Finished</dt>
                  <dd><Timestamp value={view.task.completed_at} format="datetime" /></dd>
                </div>
              {/if}
            </dl>
          </Card>

          <Card title="What was asked">
            {#if view.asked.trim()}
              <FoldedText text={view.asked} words />
            {:else}
              <EmptyState size="sm">No request is recorded.</EmptyState>
            {/if}
          </Card>

          <Card title="Transcript">
            {#snippet actions()}
              {#if view.files.length > 1}
                <Select
                  value={String(chosen)}
                  options={copies(view)}
                  ariaLabel="Copy"
                  onValueChange={(file) => choose(Number(file))}
                />
              {/if}
            {/snippet}
            <LoadState
              scope="card"
              {loading}
              {error}
              hasData={view.file === chosen}
              loadingLabel="Loading transcript…"
              onRetry={load}
            >
              {#if view.model_text_hidden}
                <Alert appearance="inline" variant="info">
                  The task asked {view.task.user.display_name} something, so what the model wrote is not
                  shown.
                </Alert>
              {/if}
              {#if entries.length}
                <ol class="divided-list">
                  {#key view.file}
                    {#each entries as entry, i (i)}
                      <li class="entry">{@render row(entry, view)}</li>
                    {/each}
                  {/key}
                </ol>
                <LoadMore
                  onload={loadMore}
                  hasMore={next !== null}
                  loading={loadingMore}
                  error={moreError}
                />
              {:else}
                <EmptyState size="sm">
                  {view.model_text_hidden
                    ? 'The model used no tools.'
                    : 'The run ended before the model did anything.'}
                </EmptyState>
              {/if}
            </LoadState>
          </Card>
        </div>
      {/if}
    </LoadState>
  {/if}
</div>

<style>
  .cards {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
  }
  .entry {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }
  .head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-1) var(--space-2);
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .when {
    margin-inline-start: auto;
  }
  .instead {
    font-size: var(--text-sm);
  }
</style>
