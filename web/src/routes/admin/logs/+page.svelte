<script lang="ts">
  import { ArrowUpRight, X } from '@lucide/svelte';
  import { onDestroy, onMount, tick, untrack } from 'svelte';
  import { page } from '$app/state';
  import { createUrlSelection } from '$lib/navigation/urlSelection.svelte';
  import {
    adminLogStreamUrl,
    getAdminLogPage,
    getAdminLogSources,
    type AdminLogFilters,
    type AdminLogRecord,
    type AdminLogSource,
  } from '$lib/api';
  import {
    Alert,
    Icon,
    Button,
    Chip,
    EmptyState,
    Input,
    Select,
    LoadState,
    CopyButton,
    LoadMore,
    LogPane,
  } from '@minot/ui';
  import { mergeRecords, trimBuffer } from '$lib/admin/logRecords';
  import { taskPage } from '$lib/admin/traffic';
  import { notifyError } from '@minot/ui/stores/notices';
  import { latest } from '@minot/ui/ui/latest';
  import {
    holdScrollPosition,
    scrollToBottom as scrollPaneToBottom,
  } from '@minot/ui/ui/tailFollow';

  const PAGE = 200;

  const LEVELS = [
    { value: '', label: 'All levels' },
    { value: 'DEBUG', label: 'Debug and up' },
    { value: 'INFO', label: 'Info and up' },
    { value: 'WARNING', label: 'Warning and up' },
    { value: 'ERROR', label: 'Error and up' },
  ];

  let sources = $state<AdminLogSource[]>([]);
  let sourceId = $state('app');
  let sourcesReady = $state(false);
  let taskFilter = $state<number | null>(null);
  // The task is in the URL too, so another page can link to one task's entries.
  interface Selection {
    source: string;
    task: number | null;
  }
  const sourceSel = createUrlSelection<Selection>({
    key: 'adminLogs',
    params: ['source', 'task'],
    encode: ({ source, task }) => ({ source, ...(task === null ? {} : { task: String(task) }) }),
    decode(params) {
      if (!sourcesReady) return null;
      const source = params.source || 'app';
      if (!sources.some((item) => item.id === source)) return null;
      const task = source === 'tasks' && /^[1-9]\d{0,14}$/.test(params.task ?? '');
      return { source, task: task ? Number(params.task) : null };
    },
    read: () => (sourcesReady ? { source: sourceId, task: taskFilter } : null),
    apply: applySelection,
  });
  let lastUrl = page.url;
  $effect(() => {
    const url = page.url;
    if (url === lastUrl) return;
    lastUrl = url;
    untrack(() => {
      if (sourcesReady) applySelection(sourceSel.current() ?? { source: 'app', task: null });
    });
  });
  sourceSel.start();

  let records = $state<AdminLogRecord[]>([]);
  let loading = $state(true);
  let loadingOlder = $state(false);
  let error = $state('');
  let truncated = $state(false);
  let nextBefore = $state<string | null>(null);
  let tailCursor = $state<string | null>(null);

  // Filters. `applied` is what the last fetch used; the inputs are free to
  // diverge until Apply, so typing a search does not fire a request per
  // keystroke against a file scan.
  let level = $state('');
  let query = $state('');
  let userFilter = $state('');
  let applied = $state<AdminLogFilters>({});

  let live = $state(false);
  let stream: EventSource | null = null;
  let streamRetries = 0;
  let streamRetryTimer: ReturnType<typeof setTimeout> | null = null;
  let logEl = $state<HTMLElement>();
  let atBottom = $state(true);

  const MAX_STREAM_RETRIES = 5;

  let activeSource = $derived(sources.find((s) => s.id === sourceId) ?? null);
  let sourceOptions = $derived(
    sources.map((s) => ({
      value: s.id,
      label: s.available ? s.label : `${s.label} (unavailable)`,
    })),
  );
  let isTaskSource = $derived(sourceId === 'tasks');
  // Compared against the filters the *current* source actually uses. A user
  // typed on the tasks source has no control on the app source, so including it
  // unconditionally would latch the button on "Apply" for the rest of the
  // session with nothing able to clear it.
  let filtersDirty = $derived(
    (applied.level ?? '') !== level ||
      (applied.q ?? '') !== query.trim() ||
      (isTaskSource ? (applied.user_id ?? '') !== userFilter.trim() : false),
  );

  function currentFilters(): AdminLogFilters {
    const f: AdminLogFilters = {};
    if (level) f.level = level;
    if (query.trim()) f.q = query.trim();
    if (userFilter.trim() && isTaskSource) f.user_id = userFilter.trim();
    if (taskFilter !== null && isTaskSource) f.task_id = taskFilter;
    return f;
  }

  function filterByTask(id: number) {
    sourceSel.push({ source: sourceId, task: id });
  }

  function clearTaskFilter() {
    sourceSel.push({ source: sourceId, task: null });
  }

  function describeError(e: unknown): string {
    const msg = e instanceof Error ? e.message : String(e);
    // The endpoint 409s an unavailable source with its reason; surface the
    // source's own detail rather than a bare status, which reads as a bug.
    if (msg.includes('409') && activeSource?.detail) return activeSource.detail;
    return msg || 'Failed to load logs';
  }

  async function loadSources() {
    try {
      const resp = await getAdminLogSources();
      sources = resp.sources;
      sourcesReady = true;
      const selection = sourceSel.current();
      sourceId = selection?.source ?? 'app';
      taskFilter = selection?.task ?? null;
    } catch (e) {
      error = describeError(e);
    }
  }

  // Two rapid Apply/Refresh/source clicks can resolve out of order, which would
  // otherwise pair one query's records with another query's `applied` filters —
  // or prepend an unfiltered older page onto a filtered transcript. Invalidated
  // on unmount too, or a late page reopens the live tail on a dead page.
  const loads = latest();

  async function load({ keepLive = false } = {}) {
    if (!keepLive) stopStream();
    const current = loads.next();
    loading = true;
    error = '';
    applied = currentFilters();
    try {
      const page = await getAdminLogPage(sourceId, { ...applied, limit: PAGE });
      if (!current()) return;
      records = page.records;
      nextBefore = page.next_before;
      tailCursor = page.tail_cursor;
      truncated = page.truncated;
      await tick();
      if (!current()) return;
      scrollToBottom();
      if (live) startStream();
    } catch (e) {
      if (!current()) return;
      records = [];
      nextBefore = null;
      tailCursor = null;
      error = describeError(e);
      live = false;
    } finally {
      if (current()) loading = false;
    }
  }

  async function loadOlder() {
    if (!nextBefore || loadingOlder || loading) return;
    // Starting a request of its own is safe: the guard above means no `load`
    // is in flight to be superseded by it, and any `load` after it supersedes it.
    const current = loads.next();
    loadingOlder = true;
    // Prepending shifts everything down by the height of what was added, and a
    // reader walking backwards through the log must not lose their place.
    const restore = logEl ? holdScrollPosition(logEl) : null;
    try {
      const page = await getAdminLogPage(sourceId, {
        ...applied,
        limit: PAGE,
        before: nextBefore,
      });
      // A filter change or source switch landed while this was in flight; its
      // records belong to a query the transcript no longer shows.
      if (!current()) return;
      records = [...page.records, ...records];
      nextBefore = page.next_before;
      truncated = page.truncated;
      await tick();
      restore?.();
    } catch (e) {
      if (current()) notifyError(describeError(e), { key: 'admin-logs:older' });
    } finally {
      loadingOlder = false;
    }
  }

  function startStream() {
    stopStream();
    if (!tailCursor || !activeSource?.available) return;
    // Built from the *current* cursor every time, so a reconnect resumes where
    // the client actually is. The URL an EventSource retries is fixed at
    // construction, which is why reconnects are handled by opening a new one
    // rather than letting the browser retry this one.
    const es = new EventSource(adminLogStreamUrl(sourceId, tailCursor, applied), {
      withCredentials: true,
    });
    stream = es;

    es.addEventListener('records', (ev) => {
      let payload: { records: AdminLogRecord[]; cursor: string; reset: boolean };
      try {
        payload = JSON.parse((ev as MessageEvent).data);
      } catch {
        return;
      }
      tailCursor = payload.cursor;
      streamRetries = 0;
      // A reset means the live file rotated: the transcript no longer
      // continues, so replace rather than append.
      const merged = payload.reset ? payload.records : mergeRecords(records, payload.records);
      const { records: kept, trimmed } = trimBuffer(merged);
      records = kept;
      if (payload.reset || trimmed) {
        // Trimming drops the oldest rows, so `nextBefore` no longer abuts the
        // top of the buffer — paging older would leave an invisible hole.
        nextBefore = null;
      }
    });

    es.addEventListener('reset', () => {
      // The cursor outlived its file. Re-seed from a fresh page.
      stopStream();
      void load({ keepLive: true });
    });

    // Named `stream_error` server-side: a frame named `error` would land on the
    // built-in connection-error listener below, where readyState is OPEN, and
    // be discarded unread.
    es.addEventListener('stream_error', () => {
      stopStream();
      live = false;
      notifyError('Live tail stopped: the log could not be read.', {
        key: 'admin-logs:stream',
      });
    });

    es.addEventListener('error', () => {
      // The browser's own retry would re-request the URL as built — i.e. from
      // the seed cursor — replaying everything since. Close it and re-open from
      // the cursor we have actually reached.
      es.close();
      if (stream !== es || !live) return;
      stream = null;
      streamRetries += 1;
      if (streamRetries > MAX_STREAM_RETRIES) {
        live = false;
        notifyError('Live tail disconnected.', { key: 'admin-logs:stream' });
        return;
      }
      const delay = Math.min(1000 * 2 ** (streamRetries - 1), 15_000);
      streamRetryTimer = setTimeout(() => {
        streamRetryTimer = null;
        if (live) startStream();
      }, delay);
    });
  }

  function stopStream() {
    if (streamRetryTimer !== null) {
      clearTimeout(streamRetryTimer);
      streamRetryTimer = null;
    }
    streamRetries = 0;
    stream?.close();
    stream = null;
  }

  function toggleLive() {
    live = !live;
    if (live) startStream();
    else stopStream();
  }

  function scrollToBottom() {
    if (logEl) scrollPaneToBottom(logEl);
  }

  function pickSource(id: string) {
    // A task id means nothing to the app-log source, and leaving it set would
    // show a chip the new source cannot honour.
    sourceSel.push({ source: id, task: null });
  }

  function applySelection({ source, task }: Selection) {
    if (source === sourceId && task === taskFilter) return;
    if (source !== sourceId) records = [];
    sourceId = source;
    taskFilter = task;
    void load();
  }

  function levelClass(l: string): string {
    const upper = l.toUpperCase();
    if (upper === 'ERROR' || upper === 'CRITICAL' || upper === 'FATAL') return 'lvl-error';
    if (upper === 'WARNING' || upper === 'WARN') return 'lvl-warn';
    if (upper === 'DEBUG') return 'lvl-debug';
    return 'lvl-info';
  }

  function shortTime(ts: string | null): string {
    if (!ts) return '';
    // Deliberately not converted to the viewer's zone: the value is what the
    // server wrote, and shifting it makes a line un-greppable against the file
    // it came from. The source's `time_basis` is labelled in the toolbar.
    return ts.replace('T', ' ').replace(/\.\d+$/, '');
  }

  function logText(): string {
    return records
      .map((r) =>
        [
          shortTime(r.timestamp),
          r.level,
          r.logger ?? (r.task_id ? `task ${r.task_id}` : ''),
          r.message,
        ]
          .filter(Boolean)
          .join(' '),
      )
      .join('\n');
  }

  onMount(async () => {
    await loadSources();
    await load();
  });

  onDestroy(() => {
    loads.dispose();
    stopStream();
  });
</script>

<div class="settings logs-page card-pane">
  <!-- A field tier row: two Selects, two text inputs, a Chip and a Button in
       one bar. Without the scope the inputs are the only members iOS floors at
       16px, so on a phone they stand a head above everything beside them. -->
  <div class="log-toolbar toolbar control-row">
    <Select
      value={sourceId}
      options={sourceOptions}
      onValueChange={pickSource}
      ariaLabel="Log source"
      size="md"
    />
    <Select
      value={level}
      options={LEVELS}
      onValueChange={(v) => (level = v)}
      ariaLabel="Minimum level"
      size="md"
    />
    <!-- An ordinary search box, deliberately not monospace: it takes prose, not
         an id. It already covers what a logger filter did — `q` is matched
         against the logger name as well as the message, so typing a namespace
         narrows to it (a substring rather than a prefix, which is the more
         forgiving of the two when you are guessing at a name). -->
    <Input
      bind:value={query}
      size="toolbar"
      class="log-filter"
      placeholder="Search…"
      aria-label="Search log text"
    />
    {#if isTaskSource}
      <Input
        bind:value={userFilter}
        size="toolbar"
        class="log-filter"
        placeholder="User"
        aria-label="Filter by user"
        monospace
      />
    {/if}
    <!-- Grouped so the actions can be broken onto a row of their own under
         768px. `display: contents` above that breakpoint, so on a wide screen
         they stay direct flex items of the toolbar and the bar is unchanged. -->
    <div class="log-actions">
      <Button onclick={() => load()} {loading} loadingLabel="Loading…">
        {filtersDirty ? 'Apply' : 'Refresh'}
      </Button>
      <Chip checked={live} onclick={toggleLive} title="Follow new entries as they arrive">
        {live ? 'Live' : 'Follow'}
      </Chip>
      {#if taskFilter !== null}
        <!-- Set by clicking a `task N` cell or by a link from another page; there
             is no input for it, because picking a task off a row you are already
             reading is the way you actually arrive at one. -->
        <!-- Filled to show the filter is on, but a click clears it rather than
             toggling, so it is not a pressed button. -->
        <Chip
          checked
          aria-pressed={undefined}
          onclick={clearTaskFilter}
          title="Clear the task filter"
        >
          task {taskFilter}
          <Icon icon={X} size="sm" />
        </Chip>
      {/if}
    </div>
  </div>

  {#if activeSource}
    <p class="source-note caption">
      {activeSource.description}
      {#if activeSource.available}
        <span class="source-meta">
          {activeSource.time_basis === 'utc' ? 'Timestamps in UTC.' : 'Timestamps in server time.'}
          {#if activeSource.path}<code>{activeSource.path}</code>{/if}
        </span>
      {/if}
    </p>
  {/if}

  {#if error}
    <Alert appearance="inline" variant="danger" role="alert">{error}</Alert>
  {/if}

  {#if !error && activeSource && !activeSource.available}
    <Alert appearance="inline" variant="info">{activeSource.detail}</Alert>
  {/if}

  <LogPane label="Log entries" height="auto" bind:atBottom bind:ref={logEl}>
    <!-- A failed load is the alert above, beside the filters that caused it. -->
    <LoadState loading={loading && records.length === 0} empty={records.length === 0 && !error}>
      {#snippet emptyState()}
        <EmptyState>
          {applied.q || applied.level || applied.user_id || applied.task_id
            ? 'No entries match these filters.'
            : 'No entries yet.'}
        </EmptyState>
      {/snippet}
      <LoadMore
        onload={loadOlder}
        hasMore={!!nextBefore}
        loading={loadingOlder}
        label="Load older"
        note={truncated
          ? 'Stopped after scanning the size limit without a match. Narrow the search or pick a higher level.'
          : undefined}
      />

      {#each records as record (record.cursor)}
        <div class="log-row {levelClass(record.level)}">
          <span class="log-time">{shortTime(record.timestamp)}</span>
          <span class="log-level">{record.level}</span>
          <span class="log-origin">
            {#if record.task_id !== null}
              <button
                type="button"
                class="log-task"
                title="Show only this task"
                onclick={() => filterByTask(record.task_id as number)}
              >
                task {record.task_id}
              </button>
              <a
                class="log-open"
                href={taskPage(record.task_id, 'logs')}
                title="Open this task"
                aria-label="Open task {record.task_id}"><Icon icon={ArrowUpRight} size="xs" /></a
              >
              {#if record.user_id}<span class="log-user">{record.user_id}</span>{/if}
            {:else if record.logger}
              {record.logger}
            {/if}
          </span>
          <span class="log-message">{record.message}</span>
        </div>
      {/each}
    </LoadState>
  </LogPane>

  <div class="log-footer">
    <span class="log-count caption num">{records.length} shown</span>
    {#if records.length > 0}
      <CopyButton variant="button" text={logText} copiedLabel="Copied {records.length} lines" />
    {/if}
    {#if !atBottom && records.length > 0}
      <Button variant="secondary" size="sm" onclick={scrollToBottom}>Jump to latest</Button>
    {/if}
  </div>
</div>

<style>
  .logs-page {
    /* Width comes from the admin layout, shared with the other two pages. */
    display: flex;
    flex-direction: column;
    min-height: 0;
  }

  .log-toolbar {
    margin-bottom: var(--space-3);
  }

  /* Input stretches to its container by default, which puts each text field on
     a row of its own and turns a six-control toolbar into a column. Bounded
     here rather than in the component: full-width is right in a settings form.
     :global() because the subject is inside a component — scoped to the
     toolbar, so it is placement, not a leak. */
  .log-toolbar :global(.log-filter) {
    min-width: 9rem;
    max-width: 16rem;
  }

  /* Transparent to layout by default: the actions are laid out by the toolbar
     itself, exactly as they were before they were grouped. */
  .log-actions {
    display: contents;
  }

  @media (max-width: 768px) {
    /* On a phone the fields are floored to 16px while Button and Chip
       deliberately are not, so an action landing beside a field is visibly
       shorter than it — and where the wrap happened to fall decided which.
       Giving the actions a row of their own settles the order and removes the
       mismatch from view without restyling the control system, which is a
       design change rather than a bug fix (ISSUE-220).

       A width query, though the floor it answers to is `pointer: coarse`: this
       is the layout ISSUE-220 asked for, and the two Selects on the fields row
       are unfloored either way, so a coarse-pointer tablet above 768px keeps a
       height mismatch this does not claim to fix. */
    .log-actions {
      display: flex;
      flex-basis: 100%;
      align-items: center;
      gap: var(--space-2);
    }
  }

  .source-note {
    margin: 0 0 var(--space-3);
  }

  .source-meta {
    display: block;
    margin-top: var(--space-1);
  }

  /* Placement only: a bounded pane that fills the page's column rather than a
     growing page, so the toolbar and footer stay reachable with thousands of
     lines loaded. */
  .logs-page :global(.ui-log-pane) {
    flex: 1;
    min-height: 20rem;
    max-height: 70vh;
  }

  .log-row {
    display: grid;
    grid-template-columns: auto auto minmax(0, 12rem) minmax(0, 1fr);
    gap: var(--space-2);
    /* No vertical padding: line-height already supplies the leading, and a log
       pane earns its keep by fitting lines on screen. */
    padding: 0 var(--space-1);
    border-radius: var(--radius-sm);
  }

  .log-row:hover {
    background: var(--hover-bg);
  }

  .log-time {
    color: var(--text-dim);
    white-space: nowrap;
  }

  .log-level {
    /* Fixed width, or a WARNING row shifts every column after it (the same
       reason a status chip needs a min-width). */
    min-width: 4.5rem;
    font-weight: var(--weight-semibold);
  }

  .lvl-error .log-level {
    color: var(--status-danger-fg);
  }

  .lvl-warn .log-level {
    color: var(--status-warn-fg);
  }

  .lvl-info .log-level {
    color: var(--status-info-fg);
  }

  .lvl-debug .log-level {
    color: var(--text-dim);
  }

  .log-origin {
    color: var(--text-muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  /* A `task N` cell filters to that task. Styled as inherited text rather than
     a control: it sits inside a dense monospace grid where a button box would
     add a row of visual noise per line. */
  .log-task {
    background: none;
    border: none;
    padding: 0;
    font: inherit;
    color: var(--link);
    cursor: pointer;
  }

  .log-task:hover {
    text-decoration: underline;
  }

  .log-open {
    color: var(--text-dim);
  }

  .log-open:hover {
    color: var(--link);
  }

  .log-user {
    margin-left: var(--space-1);
    color: var(--text-dim);
  }

  /* Wrap rather than scroll horizontally: a traceback is the payload, and a
     pane that scrolls sideways hides the end of every line that matters. */
  .log-message {
    color: var(--text-primary);
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }

  .log-footer {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    margin-top: var(--space-2);
  }

  .log-count {
    flex: 1;
  }

  @media (max-width: 640px) {
    .log-row {
      grid-template-columns: minmax(0, 1fr);
      gap: 0;
      padding-bottom: var(--space-2);
    }

    .log-origin {
      font-size: var(--text-2xs);
    }
  }
</style>
