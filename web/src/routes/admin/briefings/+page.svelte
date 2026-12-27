<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    AuthError,
    GroupApiError,
    getAdminBriefings,
    holdAdminBriefing,
    resumeAdminBriefing,
    deleteAdminBriefing,
    type AdminBriefingKind,
    type AdminPersonalBriefing,
    type AdminGroupBriefing,
    type StepUpProof,
  } from '$lib/api';
  import {
    Badge,
    ConfirmDialog,
    DataTable,
    EmptyState,
    Input,
    KebabMenu,
    LoadState,
    type DataTableColumn,
    type KebabItem,
    Card,
    Timestamp,
  } from '@minot/ui';
  import { ConfirmStepUpDialog } from '$lib/components/settings';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import ScheduleText from '$lib/components/briefings/settings/ScheduleText.svelte';
  import { channelLabel, derivedTitle } from '$lib/components/briefings/settings/briefingSettings';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';

  /** One row of either list, in the shape the table draws. */
  interface Row {
    kind: AdminBriefingKind;
    id: number;
    name: string;
    title: string;
    owner: string;
    /** Group owners, under the group's name; empty for a personal row. */
    owners: string;
    cron: string;
    timezone: string | null;
    delivery: string;
    state: 'running' | 'off' | 'held';
    lastRun: string | null;
  }

  let personal = $state<AdminPersonalBriefing[] | null>(null);
  let group = $state<AdminGroupBriefing[]>([]);
  let loadError = $state('');
  let filter = $state('');
  let busy = $state(false);
  const pausing = createConfirm<Row>();
  const deleting = createConfirm<Row>();

  function stateOf(enabled: boolean, held: unknown): Row['state'] {
    if (held) return 'held';
    return enabled ? 'running' : 'off';
  }

  function personalRow(b: AdminPersonalBriefing): Row {
    return {
      kind: 'personal',
      id: b.id,
      name: b.name,
      title: b.title || derivedTitle(b.name),
      owner: b.owner_label,
      owners: '',
      cron: b.cron,
      timezone: b.timezone,
      delivery: channelLabel(b.output),
      state: stateOf(b.enabled, b.held),
      lastRun: b.last_run_at,
    };
  }

  function groupRow(b: AdminGroupBriefing): Row {
    return {
      kind: 'group',
      id: b.id,
      name: b.name,
      title: b.title || derivedTitle(b.name),
      owner: b.group_label,
      owners: b.owners.join(', '),
      cron: b.cron,
      timezone: b.timezone,
      delivery: channelLabel(b.channel),
      state: stateOf(b.enabled, b.held),
      lastRun: b.last_published_at,
    };
  }

  function matches(row: Row, needle: string): boolean {
    if (!needle) return true;
    return [row.owner, row.owners, row.title, row.name].some((text) =>
      text.toLowerCase().includes(needle),
    );
  }

  const needle = $derived(filter.trim().toLowerCase());
  const personalRows = $derived(
    (personal ?? []).map(personalRow).filter((r) => matches(r, needle)),
  );
  const groupRows = $derived(group.map(groupRow).filter((r) => matches(r, needle)));

  const STATE_LABEL = { running: 'Running', off: 'Off', held: 'Paused by admin' } as const;
  const STATE_VARIANT = { running: 'success', off: 'neutral', held: 'warn' } as const;

  async function load() {
    try {
      const view = await getAdminBriefings();
      personal = view.personal;
      group = view.group;
      loadError = '';
    } catch (e) {
      if (e instanceof AuthError) {
        window.location.assign(`${base}/login`);
        return;
      }
      const message = e instanceof Error ? e.message : 'Briefings could not be loaded.';
      // A failed first load has nowhere else to go; a failed reload keeps the list.
      if (personal === null) loadError = message;
      else notifyError(message);
    }
  }
  onMount(load);

  function failed(e: unknown, fallback: string) {
    if (e instanceof AuthError) {
      window.location.assign(`${base}/login`);
      return;
    }
    if (e instanceof GroupApiError && e.code === 'migration_pending') {
      notifyError(
        'This briefing came from a migration that is still under review. Cut it over or ' +
          'roll it back with istota briefings migrate on the host, then delete it.',
      );
      return;
    }
    notifyError(e instanceof Error && e.message ? e.message : fallback);
  }

  async function pause(row: Row) {
    if (busy) return;
    busy = true;
    try {
      await holdAdminBriefing(row.kind, row.id);
    } catch (e) {
      failed(e, 'The briefing could not be paused.');
    } finally {
      await load();
      busy = false;
    }
  }

  async function resume(row: Row) {
    if (busy) return;
    busy = true;
    try {
      await resumeAdminBriefing(row.kind, row.id);
    } catch (e) {
      failed(e, 'The briefing could not be resumed.');
    } finally {
      await load();
      busy = false;
    }
  }

  async function deleteBriefing(row: Row, proof: StepUpProof) {
    await deleteAdminBriefing(row.kind, row.id, row.name, proof);
    notifySuccess(`${row.title} deleted.`);
  }

  function rowActions(row: Row): KebabItem[] {
    return [
      row.state === 'held'
        ? { label: 'Resume', disabled: busy, onSelect: () => resume(row) }
        : { label: 'Pause', disabled: busy, onSelect: () => pausing.ask(row) },
      { label: 'Delete', danger: true, disabled: busy, onSelect: () => deleting.ask(row) },
    ];
  }

  function deleteMessage(row: Row): string {
    return row.kind === 'personal'
      ? `Delete ${row.title} for ${row.owner}? Its schedule and blocks are removed. ` +
          "Past editions stay in the owner's archive."
      : `Delete ${row.title} from ${row.owner}? It stops running and leaves the ` +
          "group's settings. Members keep its published editions.";
  }

  const columnsFor = (ownerHeading: string): DataTableColumn<Row>[] => [
    {
      key: 'briefing',
      label: 'Briefing',
      value: (r) => r.title,
      sortable: true,
      primary: true,
    },
    { key: 'owner', label: ownerHeading, value: (r) => r.owner, sortable: true, cardHidden: true },
    { key: 'schedule', label: 'Runs', value: (r) => r.cron, width: '11rem', cardHidden: true },
    {
      key: 'delivery',
      label: 'Delivery',
      value: (r) => r.delivery,
      width: '6rem',
      cardHidden: true,
    },
    {
      key: 'state',
      label: 'State',
      value: (r) => STATE_LABEL[r.state],
      width: '9rem',
      cardHidden: true,
    },
    {
      key: 'last',
      label: 'Last run',
      value: (r) => r.lastRun,
      sortable: true,
      width: '7rem',
      cardHidden: true,
    },
    {
      key: 'actions',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ];
</script>

{#snippet state(row: Row)}
  <Badge size="sm" variant={STATE_VARIANT[row.state]}>{STATE_LABEL[row.state]}</Badge>
{/snippet}

{#snippet owner(row: Row)}
  {row.owner}{#if row.owners}<span class="caption owners">{row.owners}</span>{/if}
{/snippet}

{#snippet cell(row: Row, col: DataTableColumn<Row>)}
  {#if col.key === 'briefing'}
    <span class="name">
      <span class="title-card">{row.title}</span>
      <span class="card-only">{@render state(row)}</span>
    </span>
    <p class="caption">{row.name}</p>
    <p class="caption card-only">{row.owner} · {row.delivery}</p>
    <p class="caption card-only">
      <ScheduleText cron={row.cron} />{row.timezone ? `, ${row.timezone}` : ''}
    </p>
  {:else if col.key === 'owner'}
    {@render owner(row)}
  {:else if col.key === 'schedule'}
    <ScheduleText cron={row.cron} />
    {#if row.timezone}<p class="caption">{row.timezone}</p>{/if}
  {:else if col.key === 'state'}
    {@render state(row)}
  {:else if col.key === 'last'}
    <Timestamp value={row.lastRun} format="relative" empty="Never" />
  {:else if col.key === 'actions'}
    <KebabMenu items={rowActions(row)} ariaLabel="Actions for {row.title}" />
  {:else}
    {col.value(row)}
  {/if}
{/snippet}

<div class="settings admin-page card-pane">
  <LoadState
    loading={personal === null && !loadError}
    error={loadError}
    loadingLabel="Loading briefings…"
  >
    {#if personal}
      <div class="filter-row toolbar control-row">
        <Input
          type="search"
          size="toolbar"
          class="filter-input"
          aria-label="Filter briefings"
          placeholder="Filter by owner, group or title"
          bind:value={filter}
        />
      </div>
      <Card
        title="Personal briefings"
        description="A paused briefing does not run, and its owner cannot turn it back on until an administrator resumes it."
      >
        {#if personalRows.length}
          <DataTable
            columns={columnsFor('Owner')}
            rows={personalRows}
            {cell}
            rowKey={(r) => r.id}
            label="Personal briefings"
            firstDirection="ascending"
            bleed
            cards
          />
        {:else if needle}
          <EmptyState size="sm">No personal briefings match the filter.</EmptyState>
        {:else}
          <EmptyState size="sm">No personal briefings yet.</EmptyState>
        {/if}
      </Card>

      <Card
        title="Group briefings"
        description="Deleting a group briefing removes it from the group's settings. Members keep its published editions."
      >
        {#if groupRows.length}
          <DataTable
            columns={columnsFor('Group')}
            rows={groupRows}
            {cell}
            rowKey={(r) => r.id}
            label="Group briefings"
            firstDirection="ascending"
            bleed
            cards
          />
        {:else if needle}
          <EmptyState size="sm">No group briefings match the filter.</EmptyState>
        {:else}
          <EmptyState size="sm">No group briefings yet.</EmptyState>
        {/if}
      </Card>
    {/if}
  </LoadState>
</div>

<ConfirmDialog
  bind:open={pausing.open}
  title="Pause briefing"
  message={pausing.target
    ? `Pause ${pausing.target.title} for ${pausing.target.owner}? It will not run until an administrator resumes it.`
    : ''}
  confirmLabel="Pause"
  busyLabel="Pausing…"
  confirmVariant="primary"
  onConfirm={() => pausing.target && pause(pausing.target)}
/>

{#if deleting.target}
  {@const row = deleting.target}
  <ConfirmStepUpDialog
    bind:open={deleting.open}
    title="Delete briefing"
    message={deleteMessage(row)}
    challenge={row.name}
    action="admin_briefing_delete"
    onConfirm={(proof) => deleteBriefing(row, proof)}
    onFailed={(e) => failed(e, 'The briefing could not be deleted.')}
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
  .name {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-1) var(--space-2);
    overflow-wrap: anywhere;
  }
  .owners {
    display: block;
  }
</style>
