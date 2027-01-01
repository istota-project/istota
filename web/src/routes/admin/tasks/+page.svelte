<script lang="ts">
  import { base } from '$app/paths';
  import { page } from '$app/state';
  import { untrack } from 'svelte';
  import { AuthError, getAdminTask, type AdminTask } from '$lib/api';
  import { readRun, type TaskRun, type TaskStep } from '$lib/admin/taskSteps';
  import { taskLog } from '$lib/admin/traffic';
  import { renderUntrustedMarkdown } from '$lib/markdown';
  import { getCurrentUser } from '$lib/userContext';
  import {
    Alert,
    Badge,
    Button,
    Card,
    DataTable,
    EmptyState,
    LoadState,
    PageHeader,
    Timestamp,
    type BadgeVariant,
    type DataTableColumn,
  } from '@minot/ui';
  import { formatDuration } from '@minot/ui/dateFormat';
  import { latest } from '@minot/ui/ui/latest';
  import { usePolling } from '@minot/ui/ui/polling.svelte';

  const STATUS: Record<string, { label: string; variant: BadgeVariant }> = {
    pending: { label: 'Waiting', variant: 'neutral' },
    locked: { label: 'Running', variant: 'info' },
    running: { label: 'Running', variant: 'info' },
    pending_confirmation: { label: 'Waiting for approval', variant: 'warn' },
    completed: { label: 'Completed', variant: 'success' },
    failed: { label: 'Failed', variant: 'danger' },
    cancelled: { label: 'Cancelled', variant: 'neutral' },
  };
  const LIVE = ['pending', 'locked', 'running'];
  const POLL_MS = 5000;

  const identity = getCurrentUser();
  const asked = $derived(page.url.searchParams.get('task') ?? '');
  const id = $derived(/^[1-9]\d{0,14}$/.test(asked) ? Number(asked) : null);
  const back = $derived(
    page.url.searchParams.get('from') === 'network'
      ? { href: `${base}/admin/network/`, label: 'Network access' }
      : { href: `${base}/admin/logs/?source=tasks`, label: 'Logs' },
  );

  let shown = $state.raw<{ task: AdminTask; run: TaskRun } | null>(null);
  let loading = $state(true);
  let error = $state('');
  let gone = $state(false);
  const loads = latest();

  async function load() {
    if (id === null) return;
    const current = loads.next();
    loading = true;
    error = '';
    try {
      const { task, events } = await getAdminTask(id);
      if (!current()) return;
      shown = { task, run: readRun(events) };
      gone = false;
    } catch (e) {
      if (!current()) return;
      if (e instanceof AuthError) identity.expireSession();
      else if ((e as { status?: number }).status === 404) {
        shown = null;
        gone = true;
      } else error = 'Could not load the task.';
    } finally {
      if (current()) loading = false;
    }
  }

  $effect(() => {
    void id;
    untrack(() => {
      shown = null;
      gone = false;
      void load();
    });
  });
  usePolling(() => {
    if (shown && LIVE.includes(shown.task.status) && !loading) void load();
  }, POLL_MS);

  function sourceOf(task: AdminTask): string {
    const source = task.source_type.replaceAll('_', ' ');
    return task.job_name
      ? `${task.job_name} (${source})`
      : source.charAt(0).toUpperCase() + source.slice(1);
  }

  function noSteps(task: AdminTask): string {
    if (task.runs !== 'model') return 'This job runs a command, which records no steps.';
    return LIVE.includes(task.status) ? 'No steps yet.' : 'No steps are recorded.';
  }

  function noAnswer(task: AdminTask): string {
    if (task.runs !== 'model') return "The command's output is not shown here.";
    if (LIVE.includes(task.status)) return 'It has not finished yet.';
    if (task.status === 'pending_confirmation')
      return 'It waits for its user to approve something.';
    return 'No answer is recorded.';
  }

  const columns: DataTableColumn<TaskStep>[] = [
    { key: 'at', label: 'Time', value: (step) => step.at, width: '6.5rem', cardHidden: true },
    { key: 'text', label: 'Step', value: (step) => step.text, grow: true, primary: true },
  ];
</script>

{#snippet time(step: TaskStep)}
  <Timestamp
    class="num"
    value={step.at}
    format="time"
    options={{ hour: '2-digit', minute: '2-digit', second: '2-digit' }}
  />
{/snippet}

{#snippet cell(step: TaskStep, col: DataTableColumn<TaskStep>)}
  {#if col.key === 'at'}
    {@render time(step)}
  {:else}
    <span class="step">
      <span class="text" class:muted={step.kind === 'note'}>{step.text}</span>
      {#if step.failed}<Badge size="sm" variant="danger">Failed</Badge>{/if}
    </span>
    <div class="caption card-only">{@render time(step)}</div>
  {/if}
{/snippet}

<div class="settings admin-page card-pane">
  {#if id === null || gone}
    <PageHeader title={id === null ? 'Task' : `Task #${id}`} {back} />
    <Card>
      {#if gone}
        <EmptyState title="This task is not here">
          A finished task is deleted after a while: after 7 days, or 90 while a finding keeps it,
          unless the install says otherwise. What it sent stays under Network access. The task of a
          group's room is shown to the group's members only.
        </EmptyState>
      {:else}
        <EmptyState title="No task chosen">
          Open one from a line in Logs, or from Traffic under Network access.
        </EmptyState>
      {/if}
    </Card>
  {:else}
    <LoadState {loading} {error} hasData={!!shown} loadingLabel="Loading task…" onRetry={load}>
      {#if shown}
        {@const { task, run } = shown}
        {@const answer = run.answer || task.answer}
        {@const status = STATUS[task.status] ?? { label: task.status, variant: 'neutral' }}
        <PageHeader title="Task #{task.id}" {back} align="start">
          {#snippet badge()}<Badge size="sm" variant={status.variant}>{status.label}</Badge
            >{/snippet}
          {#snippet actions()}
            <Button size="sm" variant="secondary" href={taskLog(task.id)}>Show in Logs</Button>
          {/snippet}
        </PageHeader>
        <div class="cards">
          <Card title="Details">
            <dl class="kv-stacked">
              <div>
                <dt>User</dt>
                <dd>{task.user.display_name}</dd>
              </div>
              <div>
                <dt>Source</dt>
                <dd>{sourceOf(task)}</dd>
              </div>
              <div>
                <dt>Created</dt>
                <dd><Timestamp value={task.created_at} format="datetime" empty="—" /></dd>
              </div>
              {#if task.completed_at}
                <div>
                  <dt>Finished</dt>
                  <dd><Timestamp value={task.completed_at} format="datetime" /></dd>
                </div>
              {/if}
              {#if run.seconds}
                <div>
                  <dt>Took</dt>
                  <dd>{formatDuration(run.seconds)}</dd>
                </div>
              {/if}
              {#if task.model}
                <div>
                  <dt>Model</dt>
                  <dd>{task.model}</dd>
                </div>
              {/if}
            </dl>
          </Card>

          <Card title="Steps">
            {#snippet status()}
              {#if run.steps.length}<span class="caption num">{run.steps.length}</span>{/if}
            {/snippet}
            {#if run.steps.length}
              <DataTable
                {columns}
                rows={run.steps}
                {cell}
                rowKey={(step) => step.seq}
                label="Steps of task {task.id}"
                bleed
                cards
              />
            {:else}
              <EmptyState size="sm">{noSteps(task)}</EmptyState>
            {/if}
          </Card>

          <Card title="Answer">
            {#if run.error}
              <Alert appearance="inline" variant="danger">{run.error}</Alert>
            {/if}
            {#if answer}
              <!-- It can quote a page or a mail somebody else wrote. -->
              <div class="markdown">{@html renderUntrustedMarkdown(answer)}</div>
            {:else if !run.error}
              <EmptyState size="sm">{noAnswer(task)}</EmptyState>
            {/if}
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
  .step {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-1) var(--space-2);
  }
  .text {
    min-width: 0;
    overflow-wrap: anywhere;
    white-space: pre-line;
  }
</style>
