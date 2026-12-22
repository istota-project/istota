<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    AuthError,
    deleteAdminScheduledJob,
    getAdminScheduledJobs,
    setAdminScheduledJobEnabled,
    type AdminStatsJob,
    type StepUpProof,
  } from '$lib/api';
  import {
    Badge,
    ConfirmDialog,
    EmptyState,
    Input,
    KebabMenu,
    LoadState,
    type KebabItem,
    Card,
    Timestamp,
    Disclosure,
  } from '@minot/ui';
  import { ConfirmStepUpDialog } from '$lib/components/settings';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { notifyError, notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
  import { STATE_LABEL, STATE_VARIANT, type JobState } from '$lib/settings/jobState';

  let jobs = $state<AdminStatsJob[] | null>(null);
  let loadError = $state('');
  let filter = $state('');
  let busy = $state(false);
  const disabling = createConfirm<AdminStatsJob>();
  const deleting = createConfirm<AdminStatsJob>();

  function isModuleJob(job: AdminStatsJob): boolean {
    return job.name.startsWith('_module.');
  }

  /** Two columns, two authors: `enabled` is the user's CRON.md, a suspension
   *  is the scheduler giving up after repeated failures. A job that is both
   *  reads as disabled, the state someone chose. */
  function stateOf(job: AdminStatsJob): JobState {
    if (!job.enabled) return 'disabled';
    if (job.file_error) return 'unreadable';
    return job.auto_disabled_at ? 'suspended' : 'running';
  }

  const needle = $derived(filter.trim().toLowerCase());
  const visible = $derived(
    (jobs ?? []).filter(
      (job) =>
        !needle ||
        job.user_id.toLowerCase().includes(needle) ||
        job.name.toLowerCase().includes(needle),
    ),
  );
  const userJobs = $derived(visible.filter((job) => !isModuleJob(job)));
  const moduleJobs = $derived(visible.filter(isModuleJob));
  const runningCount = $derived((jobs ?? []).filter((job) => stateOf(job) === 'running').length);

  async function load() {
    try {
      jobs = (await getAdminScheduledJobs()).jobs;
      loadError = '';
    } catch (e) {
      if (e instanceof AuthError) {
        window.location.assign(`${base}/login`);
        return;
      }
      const message = e instanceof Error ? e.message : 'Scheduled jobs could not be loaded.';
      // A failed first load has nowhere else to go; a failed reload keeps the list.
      if (jobs === null) loadError = message;
      else notifyError(message);
    }
  }
  onMount(load);

  function failed(e: unknown, fallback: string) {
    if (e instanceof AuthError) {
      window.location.assign(`${base}/login`);
      return;
    }
    notifyError(e instanceof Error && e.message ? e.message : fallback);
  }

  async function setEnabled(job: AdminStatsJob, enabled: boolean) {
    if (busy) return;
    busy = true;
    try {
      const { outcome } = await setAdminScheduledJobEnabled(job.id, enabled);
      if (outcome === 'db_only')
        notifyWarning(
          `${job.user_id}'s CRON.md could not be updated, so the next sync will set ` +
            `${job.name} back to what the file says.`,
        );
    } catch (e) {
      failed(e, `The job could not be ${enabled ? 'enabled' : 'disabled'}.`);
    } finally {
      await load();
      busy = false;
    }
  }

  async function deleteJob(job: AdminStatsJob, proof: StepUpProof) {
    await deleteAdminScheduledJob(job.id, job.name, proof);
    notifySuccess(`${job.name} deleted.`);
  }

  function rowActions(job: AdminStatsJob): KebabItem[] {
    const items: KebabItem[] = [
      stateOf(job) === 'running'
        ? { label: 'Disable', disabled: busy, onSelect: () => disabling.ask(job) }
        : { label: 'Enable', disabled: busy, onSelect: () => setEnabled(job, true) },
    ];
    if (!isModuleJob(job))
      items.push({
        label: 'Delete',
        danger: true,
        disabled: busy,
        onSelect: () => deleting.ask(job),
      });
    return items;
  }
</script>

<div class="settings admin-page card-pane">
  <LoadState
    loading={jobs === null && !loadError}
    error={loadError}
    loadingLabel="Loading scheduled jobs…"
  >
    {#if jobs}
      <div class="filter-row toolbar control-row">
        <Input
          type="search"
          size="toolbar"
          class="filter-input"
          aria-label="Filter scheduled jobs"
          placeholder="Filter by user or job"
          bind:value={filter}
        />
        <span class="caption">{runningCount} running · {jobs.length - runningCount} stopped</span>
      </div>

      {#snippet table(rows: AdminStatsJob[], label: string)}
        <div class="table-scroll">
          <table class="table table--fixed jobs-grid" aria-label={label}>
            <thead
              ><tr
                ><th scope="col" class="col-user">User</th>
                <th scope="col" class="col-job">Job</th>
                <th scope="col" class="col-schedule">Schedule</th>
                <th scope="col" class="col-zone">Timezone</th>
                <th scope="col" class="col-state">State</th>
                <th scope="col" class="col-last">Last run</th>
                <th scope="col" class="num col-failures">Failures</th>
                <th scope="col" class="col-actions" aria-label="Actions"></th></tr
              ></thead
            >
            <tbody>
              {#each rows as job (job.id)}
                {@const state = stateOf(job)}
                <tr>
                  <td class="col-user">{job.user_id}</td>
                  <td class="col-job">
                    <div class="cell-main">{job.name}</div>
                    {#if job.file_error}<p class="caption">{job.file_error}</p>{/if}
                    {#if job.last_error}
                      <Disclosure summary="Last error">
                        <pre class="last-error">{job.last_error}</pre>
                      </Disclosure>
                    {/if}
                  </td>
                  <td class="col-schedule">
                    <code>{job.cron}</code>
                  </td>
                  <td class="col-zone truncate" title={job.timezone || "The user's own timezone"}>
                    {job.timezone || 'User'}
                  </td>
                  <td class="col-state">
                    <Badge size="sm" variant={STATE_VARIANT[state]}>{STATE_LABEL[state]}</Badge>
                  </td>
                  <td class="col-last truncate"
                    ><Timestamp value={job.last_run_at} format="relative" empty="Never" /></td
                  >
                  <td class="num col-failures" class:failing={job.consecutive_failures > 0}
                    >{job.consecutive_failures}</td
                  >
                  <td class="col-actions">
                    <KebabMenu
                      items={rowActions(job)}
                      ariaLabel="Actions for {job.user_id}/{job.name}"
                    />
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      {/snippet}

      <Card
        title="User jobs"
        description="Jobs from each user's CRON.md. Disabling writes the change to that file, so the user can turn the job back on with !cron enable. Deleting removes it from the file."
      >
        {#if userJobs.length}
          {@render table(userJobs, 'User jobs')}
        {:else if needle}
          <EmptyState size="sm">No user jobs match the filter.</EmptyState>
        {:else}
          <EmptyState size="sm">No user jobs yet.</EmptyState>
        {/if}
      </Card>

      <Card
        title="Module pollers"
        description="Jobs a module keeps for each user who has it on. They can be disabled but not deleted, since the module would create them again."
      >
        {#if moduleJobs.length}
          {@render table(moduleJobs, 'Module pollers')}
        {:else if needle}
          <EmptyState size="sm">No module pollers match the filter.</EmptyState>
        {:else}
          <EmptyState size="sm">No module pollers.</EmptyState>
        {/if}
      </Card>
    {/if}
  </LoadState>
</div>

<ConfirmDialog
  bind:open={disabling.open}
  title="Disable job"
  message={disabling.target
    ? `Disable ${disabling.target.name} for ${disabling.target.user_id}? It stops running until it is enabled again.`
    : ''}
  confirmLabel="Disable"
  busyLabel="Disabling…"
  confirmVariant="primary"
  onConfirm={() => disabling.target && setEnabled(disabling.target, false)}
/>

{#if deleting.target}
  {@const job = deleting.target}
  <ConfirmStepUpDialog
    bind:open={deleting.open}
    title="Delete job"
    message={`Delete ${job.name} for ${job.user_id}? It is removed from their CRON.md and stops running. This cannot be undone.`}
    challenge={job.name}
    action="admin_cron_delete"
    onConfirm={(proof) => deleteJob(job, proof)}
    onFailed={(e) => failed(e, 'The job could not be deleted.')}
    onSettled={load}
  />
{/if}

<style>
  .filter-row {
    flex-wrap: nowrap;
    margin-bottom: var(--space-4);
    max-width: 36rem;
  }
  .filter-row :global(.filter-input) {
    flex: 1;
  }
  .cell-main {
    overflow-wrap: anywhere;
  }
  .last-error {
    margin: 0;
    font-size: var(--text-xs);
    color: var(--status-danger-fg);
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  .failing {
    color: var(--status-danger-fg);
  }
  /* Job is the unsized column: the min-width reserves it 12rem past the sized
     ones, and adminTables.test.ts holds the sum. */
  .jobs-grid {
    min-width: 57.5rem;
  }
  .col-user {
    width: 8rem;
  }
  .col-schedule {
    width: 8rem;
  }
  .col-zone {
    width: 9rem;
  }
  .col-state {
    width: 6.5rem;
  }
  .col-last {
    width: 6.5rem;
  }
  .col-failures {
    width: 5rem;
  }
  /* Narrow: keep every column and scroll sideways; the min-width tightens
     with User, Schedule and Timezone. */
  @container settings (max-width: 40rem) {
    .jobs-grid {
      min-width: 54rem;
    }
    .col-user {
      width: 6.5rem;
    }
    .col-schedule {
      width: 7rem;
    }
    .col-zone {
      width: 8rem;
    }
  }
</style>
