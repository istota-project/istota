<script lang="ts">
  import { onMount } from 'svelte';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import {
    getSharedBlocks,
    putSharedBlock,
    deleteSharedBlock,
    runSharedBlock,
    type BriefingSourceDraft,
    type SharedBlock,
    type SharedBlockAgentRun,
    type SharedBlockRunAnswer,
    type SharedBlocksResponse,
  } from '$lib/api';
  import { waitForAnswer } from '$lib/waitForAnswer';
  import {
    Badge,
    Button,
    Card,
    Checkbox,
    ConfirmDialog,
    DataTable,
    EmptyState,
    Field,
    FormGrid,
    FormModal,
    FormStack,
    Icon,
    Input,
    KebabMenu,
    Select,
    TextArea,
    Timestamp,
    type DataTableColumn,
    type KebabItem,
    type SelectOption,
  } from '@minot/ui';
  import { notifyError, notifyWarning } from '@minot/ui/stores/notices';
  import SourceList from '../SourceList.svelte';
  import { blockIcon } from '../sourceIcons';
  import CronField from './CronField.svelte';
  import ScheduleText from './ScheduleText.svelte';
  import { uniqueName } from './briefingSettings';

  let {
    browseOptions,
    newsletterAddresses,
  }: { browseOptions: SelectOption[]; newsletterAddresses?: string[] } = $props();

  // --- Admin: shared blocks (generated once globally, read by any user) ---
  type SharedDraft = {
    name: string;
    cron: string;
    title: string;
    directive: string;
    render_mode: string;
    trusted: boolean;
    enabled: boolean;
    sources: BriefingSourceDraft[];
  };
  function emptySharedDraft(): SharedDraft {
    return {
      name: '',
      cron: '0 6 * * *',
      title: '',
      directive: '',
      render_mode: 'synthesis',
      trusted: false,
      enabled: true,
      sources: [],
    };
  }
  let sharedBlocks = $state<SharedBlock[]>([]);
  let sharedAllowedKinds = $state<string[]>(['browse', 'markets', 'email']);
  let sharedRenderModes = $state<string[]>(['synthesis', 'structured']);
  let sharedBlockTimezone = $state<string>('UTC');
  let sharedDraft = $state<SharedDraft | null>(null);
  let sharedEditingName = $state<string | null>(null); // non-null = editing existing
  let sharedRunning = $state<Set<string>>(new Set());
  // An outcome landing after unmount is dropped (ISSUE-803): its notice would
  // land on whatever page the user went to, and the daemon finishes the run.
  const unmounted = new AbortController();
  const { signal } = unmounted;
  onMount(() => () => unmounted.abort());
  const confirmSharedDelete = createConfirm<string>();

  async function reloadSharedBlocks() {
    showSharedBlocks(await getSharedBlocks());
  }

  function showSharedBlocks(resp: SharedBlocksResponse) {
    sharedBlocks = resp.shared_blocks;
    if (resp.allowed_source_kinds?.length) sharedAllowedKinds = resp.allowed_source_kinds;
    if (resp.render_modes?.length) sharedRenderModes = resp.render_modes;
    if (resp.shared_block_timezone) sharedBlockTimezone = resp.shared_block_timezone;
  }

  // Compact "last run": a short local "Mon D, HH:MM".
  const LAST_RUN = { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' } as const;

  function startNewShared() {
    sharedEditingName = null;
    sharedDraft = emptySharedDraft();
  }

  function editShared(b: SharedBlock) {
    sharedEditingName = b.name;
    sharedDraft = {
      name: b.name,
      cron: b.cron,
      title: b.title,
      directive: b.directive ?? '',
      render_mode: b.render_mode,
      trusted: b.trusted,
      enabled: b.enabled,
      sources: (b.sources ?? []).map((s) => ({
        kind: s.kind,
        config: { ...(s.config ?? {}) },
        enabled: true,
      })),
    };
  }

  // Opens the editor pre-filled with a copy under a free name rather than
  // writing immediately — the shared-block PUT is an upsert keyed on name, and
  // a definition is worth reviewing before it starts generating on a cron.
  function cloneShared(b: SharedBlock) {
    editShared(b);
    sharedEditingName = null;
    if (sharedDraft) {
      sharedDraft.name = uniqueName(
        b.name,
        sharedBlocks.map((x) => x.name),
      );
      sharedDraft.enabled = false;
    }
  }

  function sharedMenu(b: SharedBlock): KebabItem[] {
    return [
      {
        label: sharedRunning.has(b.name) ? 'Running…' : 'Run now',
        disabled: sharedRunning.has(b.name),
        onSelect: () => void doRunShared(b.name),
      },
      { label: 'Edit', onSelect: () => editShared(b) },
      { label: 'Duplicate', onSelect: () => cloneShared(b) },
      { label: 'Delete', danger: true, onSelect: () => confirmSharedDelete.ask(b.name) },
    ];
  }

  function cancelShared() {
    sharedDraft = null;
    sharedEditingName = null;
  }

  async function saveShared() {
    if (!sharedDraft) return;
    const name = sharedDraft.name.trim();
    if (!name) throw new Error('Name is required.');
    // An agent block takes no sources and is never trusted; the draft keeps
    // both so switching back to synthesis loses nothing.
    const agent = sharedDraft.render_mode === 'agent';
    const sources = agent
      ? []
      : sharedDraft.sources.map((s) => ({ kind: s.kind, config: s.config }));
    await putSharedBlock({
      name,
      cron: sharedDraft.cron.trim(),
      title: sharedDraft.title.trim(),
      directive: sharedDraft.directive.trim() || null,
      render_mode: sharedDraft.render_mode,
      trusted: agent ? false : sharedDraft.trusted,
      enabled: sharedDraft.enabled,
      sources,
    });
    await reloadSharedBlocks();
    sharedDraft = null;
    sharedEditingName = null;
  }

  // The daemon generates the block on its next tick (ISSUE-700). A gather
  // can take a minute and the model call has a three-minute ceiling, so the
  // wait is generous, and running out of it is reported as not yet answered.
  const SHARED_RUN_POLL_MS = 1500;
  const SHARED_RUN_WAIT_MS = 300_000;
  const SHARED_RUN_OUTCOMES: Record<string, string> = {
    kept_prior: 'Nothing was generated; the previous content was kept.',
    brain_unavailable: 'The primary model is unavailable; the previous content was kept.',
    failed: 'Run failed; see the daemon log.',
    not_found: 'The block was deleted before it ran.',
  };

  // The block's last Run now, as the daemon recorded it: it outlives the page
  // that pressed it, so a run finished after the user left still shows here.
  const SHARED_RUN_LABELS: Record<SharedBlockRunAnswer['outcome'], string> = {
    regenerated: 'regenerated',
    kept_prior: 'kept prior content',
    brain_unavailable: 'model unavailable, kept prior content',
    failed: 'failed',
    not_found: 'block was missing',
    queued: 'task queued',
    in_flight: 'a run was already in progress',
  };

  // An agent block's task runs for minutes after Run now is answered, so the
  // wait follows the task until the daemon captures its result.
  const AGENT_RUN_POLL_MS = 3000;
  const AGENT_RUN_WAIT_MS = 1_800_000;
  const AGENT_RUN_OUTCOMES: Record<string, string> = {
    kept_prior: 'The task gave no usable answer; the previous content was kept.',
    failed: 'The task failed; the previous content was kept. See the daemon log.',
    discarded:
      'The block was deleted or left agent mode before the task finished; nothing was written.',
  };
  const AGENT_RUN_LABELS: Record<NonNullable<SharedBlockAgentRun['outcome']>, string> = {
    regenerated: 'regenerated',
    kept_prior: 'no usable answer, kept prior content',
    failed: 'failed, kept prior content',
    discarded: 'discarded',
  };

  async function doRunShared(name: string) {
    sharedRunning = new Set(sharedRunning).add(name);
    try {
      const asked = await runSharedBlock(name);
      if (signal.aborted) return;
      await waitForSharedRun(name, asked.id);
    } catch (e) {
      if (!signal.aborted) notifyError((e as Error).message || 'Run failed');
    } finally {
      const next = new Set(sharedRunning);
      next.delete(name);
      sharedRunning = next;
    }
  }

  // A run pressed on an earlier visit is still pending: follow it, so its
  // line moves from waiting to the outcome without a reload.
  async function followPendingRun(name: string, id: string) {
    sharedRunning = new Set(sharedRunning).add(name);
    try {
      await waitForSharedRun(name, id);
    } catch (e) {
      if (!signal.aborted) notifyError((e as Error).message || 'Run failed');
    } finally {
      const next = new Set(sharedRunning);
      next.delete(name);
      sharedRunning = next;
    }
  }

  async function waitForSharedRun(name: string, id: string) {
    const settled = await waitForAnswer(
      getSharedBlocks,
      (listing) => {
        showSharedBlocks(listing);
        const block = sharedBlocks.find((b) => b.name === name);
        if (!block) return 'deleted';
        return block.status.run_answered?.id === id ? block : undefined;
      },
      { pollMs: SHARED_RUN_POLL_MS, deadlineMs: SHARED_RUN_WAIT_MS, signal },
    );
    if (signal.aborted) return;
    if (!settled) {
      notifyWarning(
        `${name}: the daemon has not answered yet. It may still be generating; ` +
          'if this persists, check that the daemon is running.',
      );
      return;
    }
    if (settled === 'deleted') {
      notifyWarning(`${name}: ${SHARED_RUN_OUTCOMES.not_found}`);
      return;
    }
    const { run_answered: answer, agent } = settled.status;
    const outcome = answer?.outcome ?? '';
    if (outcome === 'queued' || outcome === 'in_flight') {
      if (agent) await waitForAgentRun(name, agent.task_id);
      return;
    }
    const message = SHARED_RUN_OUTCOMES[outcome];
    if (outcome === 'failed') notifyError(`${name}: ${message}`);
    else if (message) notifyWarning(`${name}: ${message}`);
  }

  async function waitForAgentRun(name: string, taskId: number) {
    // The listing on screen can hold the outcome already.
    if (reportAgentRun(name, taskId)) return;
    const over = await waitForAnswer(
      getSharedBlocks,
      (listing) => {
        showSharedBlocks(listing);
        return reportAgentRun(name, taskId) || undefined;
      },
      { pollMs: AGENT_RUN_POLL_MS, deadlineMs: AGENT_RUN_WAIT_MS, signal },
    );
    if (over || signal.aborted) return;
    notifyWarning(`${name}: task #${taskId} is still running. Its outcome will show on the block.`);
  }

  /** Whether the listing says the task is over, reported if it did not succeed. */
  function reportAgentRun(name: string, taskId: number): boolean {
    const block = sharedBlocks.find((b) => b.name === name);
    if (!block) {
      notifyWarning(`${name}: ${SHARED_RUN_OUTCOMES.not_found}`);
      return true;
    }
    const run = block.status.agent;
    // A later run replaced this one; the block's own line reports it.
    if (!run || run.task_id !== taskId) return true;
    if (!run.captured) return false;
    const message = run.outcome ? AGENT_RUN_OUTCOMES[run.outcome] : undefined;
    if (run.outcome === 'failed') notifyError(`${name}: ${message}`);
    else if (message) notifyWarning(`${name}: ${message}`);
    return true;
  }

  async function doDeleteShared(name: string) {
    try {
      await deleteSharedBlock(name);
      await reloadSharedBlocks();
    } catch (e) {
      if (!signal.aborted) notifyError((e as Error).message || 'Delete failed');
    } finally {
      confirmSharedDelete.cancel();
    }
  }

  const RENDER_LABELS: Record<string, { label: string; description: string }> = {
    synthesis: { label: 'Summarized', description: 'The model writes it from the sources' },
    structured: { label: 'As is', description: 'The sources, with no model call' },
    agent: { label: 'Agent', description: 'A research task writes it from your prompt' },
  };
  const renderOptions: SelectOption[] = $derived(
    sharedRenderModes.map((m) => ({ value: m, ...(RENDER_LABELS[m] ?? { label: m }) })),
  );

  const formatLabel = (b: SharedBlock) => RENDER_LABELS[b.render_mode]?.label ?? b.render_mode;

  const columns: DataTableColumn<SharedBlock>[] = [
    { key: 'block', label: 'Block', value: (b) => b.name, primary: true, width: '16rem' },
    { key: 'schedule', label: 'Runs', value: (b) => b.cron, width: '12rem', cardHidden: true },
    {
      key: 'format',
      label: 'Format',
      value: formatLabel,
      width: '8rem',
      cardHidden: true,
    },
    { key: 'run', label: 'Last run', value: (b) => b.status.last_run_at, cardLabel: true },
    {
      key: 'actions',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ];

  $effect(() => {
    reloadSharedBlocks()
      .then(() => {
        for (const b of sharedBlocks) {
          const pending = b.status.run_pending;
          if (pending && !sharedRunning.has(b.name)) void followPendingRun(b.name, pending.id);
        }
      })
      .catch(() => (sharedBlocks = []));
  });
</script>

{#snippet cell(b: SharedBlock, col: DataTableColumn<SharedBlock>)}
  {#if col.key === 'block'}
    <span class="block-name">
      <span class="block-icon"><Icon icon={blockIcon(b.sources ?? [])} size="sm" /></span>
      <span class="title-card">{b.title || b.name}</span>
      {#if !b.enabled}<Badge size="sm">Off</Badge>{/if}
      {#if b.trusted}<Badge size="sm" variant="info">Trusted</Badge>{/if}
    </span>
    <p class="caption">{b.name}</p>
    <p class="caption card-only"><ScheduleText cron={b.cron} /> · {formatLabel(b)}</p>
  {:else if col.key === 'schedule'}
    <ScheduleText cron={b.cron} />
  {:else if col.key === 'format'}
    <span class="muted">{formatLabel(b)}</span>
  {:else if col.key === 'run'}
    <Timestamp value={b.status.last_run_at} format="datetime" options={LAST_RUN} empty="Never" />
    {#if b.status.run_pending}
      <div class="caption sb-run">Run now: waiting for the daemon</div>
    {:else if b.status.run_answered}
      <div class="caption sb-run">
        Run now: <span class:sb-run-failed={b.status.run_answered.outcome === 'failed'}
          >{SHARED_RUN_LABELS[b.status.run_answered.outcome]}</span
        >,
        <Timestamp value={b.status.run_answered.at} format="datetime" options={LAST_RUN} />
      </div>
    {/if}
    {#if b.status.agent}
      {@const run = b.status.agent}
      <div class="caption sb-agent">
        {#if !run.captured}
          Agent: queued, task #{run.task_id}
        {:else}
          Agent: <span class:sb-run-failed={run.outcome === 'failed'}
            >{run.outcome ? AGENT_RUN_LABELS[run.outcome] : 'finished'}</span
          >,
          <Timestamp value={run.answered_at} format="datetime" options={LAST_RUN} />
          {#if run.outcome !== 'regenerated' && (run.consecutive_failures ?? 0) > 1}
            ({run.consecutive_failures} in a row)
          {/if}
        {/if}
      </div>
    {/if}
  {:else}
    <KebabMenu items={sharedMenu(b)} ariaLabel="Shared block actions" />
  {/if}
{/snippet}

<Card title="Shared blocks" description={`Schedules are in ${sharedBlockTimezone}.`}>
  {#snippet actions()}
    <Button variant="secondary" size="sm" onclick={startNewShared}>New shared block</Button>
  {/snippet}
  {#if sharedBlocks.length === 0}
    <EmptyState size="sm">No shared blocks yet.</EmptyState>
  {:else}
    <DataTable
      {columns}
      rows={sharedBlocks}
      {cell}
      rowKey={(b) => b.name}
      label="Shared blocks"
      bleed
      cards
    />
  {/if}
</Card>

{#if sharedDraft}
  {@const draft = sharedDraft}
  <FormModal
    open={true}
    title={sharedEditingName ? `Edit ${sharedEditingName}` : 'New shared block'}
    width="640px"
    submitLabel="Save shared block"
    onSubmit={saveShared}
    onCancel={cancelShared}
  >
    <FormStack>
      <FormGrid min="14rem">
        <Field label="Title">
          <Input placeholder="World headlines" bind:value={draft.title} />
        </Field>
        <Field
          label="Name"
          hint="What briefings refer to it by: lowercase letters, digits, - and _. It cannot change later."
        >
          <Input
            placeholder="world-headlines"
            bind:value={draft.name}
            disabled={!!sharedEditingName}
          />
        </Field>
        <CronField bind:value={draft.cron} zone={`in ${sharedBlockTimezone}`} />
        <Field label="Format">
          <Select
            value={draft.render_mode}
            options={renderOptions}
            onValueChange={(v) => (draft.render_mode = v)}
            ariaLabel="Format"
            fullWidth
          />
        </Field>
      </FormGrid>
      {#if draft.render_mode === 'agent'}
        <Field
          label="Task prompt"
          hint="Runs as a sandboxed research task with the browse skill. Its answer is published as the block, unchanged."
        >
          <TextArea rows={16} bind:value={draft.directive} />
        </Field>
      {:else}
        <SourceList
          bind:sources={draft.sources}
          kinds={sharedAllowedKinds}
          {browseOptions}
          {newsletterAddresses}
        />
        {#if draft.render_mode === 'synthesis'}
          <Field label="Instructions" hint="How to treat the sources. Optional.">
            <TextArea rows={3} bind:value={draft.directive} />
          </Field>
        {/if}
        <Field
          label="Trusted"
          checkbox
          hint="Leave off for anything a stranger can write into, such as mail and web pages."
        >
          <Checkbox bind:checked={draft.trusted} />
        </Field>
      {/if}
      <Field
        label="Enabled"
        checkbox
        hint="When off, it is not made again and keeps its last content."
      >
        <Checkbox bind:checked={draft.enabled} />
      </Field>
    </FormStack>
  </FormModal>
{/if}

{#if confirmSharedDelete.target}
  <ConfirmDialog
    bind:open={confirmSharedDelete.open}
    title="Delete shared block"
    confirmLabel="Delete"
    onConfirm={() => confirmSharedDelete.target && doDeleteShared(confirmSharedDelete.target)}
  >
    {#snippet body()}
      <p>
        Are you sure you want to delete the shared block <strong
          >{confirmSharedDelete.target}</strong
        >? The last generated value stays until it goes stale. Users referencing it lose the section
        once it expires.
      </p>
    {/snippet}
  </ConfirmDialog>
{/if}

<style>
  .block-name {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-1) var(--space-2);
    overflow-wrap: anywhere;
  }
  .block-icon {
    display: inline-flex;
    color: var(--accent-amber);
  }
  .sb-run-failed {
    color: var(--status-danger-fg);
  }
</style>
