<script lang="ts">
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { onDestroy, untrack } from 'svelte';
  import { base } from '$app/paths';
  import {
    getGroup,
    getGroupBriefing,
    saveGroupBriefing,
    getBriefingAudience,
    getBriefingResources,
    approveBriefingSource,
    revokeBriefingSource,
    runGroupBriefing,
    getGroupBriefingRun,
    getGroupBriefingRuns,
    getGroupBriefingDelivery,
    retryGroupBriefingDelivery,
    type BriefingTarget,
    type GroupBriefingDefinition,
    type GroupBriefingPayload,
    type GroupBriefingGeneration,
    type BriefingAudience,
    type BriefingSourceApproval,
    type BriefingDelivery,
    type GroupBriefingRun,
    type BriefingBlock,
    type BriefingBlockTemplate,
  } from '$lib/api';
  import {
    Badge,
    Button,
    ConfirmDialog,
    DataTable,
    EmptyState,
    FormModal,
    Input,
    KebabMenu,
    Modal,
    MultiSelect,
    Alert,
    OptionCards,
    LoadState,
    Select,
    type DataTableColumn,
    type KebabItem,
    type SelectOption,
    Card,
    Field,
    FormGrid,
    FormStack,
    Checkbox,
    TextArea,
  } from '@minot/ui';
  import { briefingsRefreshNonce } from '$lib/stores/briefings';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import { getCurrentUser } from '$lib/userContext';
  import { newsletterAddresses } from '$lib/mail/newsletterAddresses';
  import { waitForAnswer } from '$lib/waitForAnswer';
  import { formatDateTime } from '@minot/ui/dateFormat';
  import BlockBuilder from './BlockBuilder.svelte';
  import BriefingEdition from './BriefingEdition.svelte';
  import CronField from './settings/CronField.svelte';
  import ScheduleCard from './settings/ScheduleCard.svelte';
  import SourceApprovalDialog from './settings/SourceApprovalDialog.svelte';
  import type { DuplicateSource } from './settings/DuplicateToGroupDialog.svelte';
  import {
    briefingSettingsUrl,
    calendarDisclosure,
    channelLabel,
    contributionLabel,
    derivedTitle,
    GROUP_SOURCE_KINDS,
    sourceKindLabel,
    sourceLabel,
  } from './settings/briefingSettings';

  let {
    group,
    name,
    target,
    channels,
    templates = [],
    browseOptions = [],
    sharedBlockOptions = [],
    onTitle,
  }: {
    group: string;
    name: string;
    target: BriefingTarget | undefined;
    channels: string[];
    templates?: BriefingBlockTemplate[];
    browseOptions?: SelectOption[];
    sharedBlockOptions?: SelectOption[];
    /** The saved title, for the page heading: blank until there is one, and
     *  null when there is no briefing to show. */
    onTitle?: (title: string | null) => void;
  } = $props();

  const identity = getCurrentUser();
  const me = identity.user.username;

  let saved = $state<GroupBriefingDefinition | null>(null);
  let loading = $state(true);
  let accessLost = $state(false);
  let busy = $state(false);

  /** The saved definition as the dialogs edit it: each saves the whole of it with
   *  its own part changed, since the server stores a definition in one piece. */
  type Schedule = {
    title: string;
    cron: string;
    timezone: string;
    channel: string;
    excluded: string[];
    enabled: boolean;
  };
  type Content = {
    mode: 'prompt' | 'blocks';
    prompt: string;
    researchEnabled: boolean;
    researchPrompt: string;
    personalInformation: boolean;
    acknowledged: boolean;
  };
  let schedule = $state<Schedule>({
    title: '',
    cron: '',
    timezone: '',
    channel: 'in_app',
    excluded: [],
    enabled: false,
  });
  let content = $state<Content>({
    mode: 'prompt',
    prompt: '',
    researchEnabled: false,
    researchPrompt: '',
    personalInformation: false,
    acknowledged: false,
  });
  let blocks = $state<BriefingBlock[]>([]);
  // The server names a source by a text id its approvals hang on; the block list
  // counts. This maps the second to the first for as long as the blocks are open.
  const sourceKeys = new Map<number, string>();
  let localId = 0;

  let scheduleDraft = $state<Schedule | null>(null);
  let contentDraft = $state<Content | null>(null);
  let switching = $state(false);
  let memberOptions = $state<SelectOption[]>([]);

  let audience = $state<BriefingAudience | null>(null);
  let resources = $state<{
    files: string[];
    calendars: SelectOption[];
    calendar_unavailable: boolean;
  }>({ files: [], calendars: [], calendar_unavailable: false });
  let reviewing = $state<BriefingSourceApproval | null>(null);

  let runs = $state<GroupBriefingRun[]>([]);
  let runsTotal = $state(0);
  let deliveries = $state<Record<number, BriefingDelivery>>({});
  let viewing = $state<GroupBriefingRun | null>(null);
  const retrying = createConfirm<GroupBriefingRun>();
  let pending = $state<GroupBriefingRun | null>(null);

  const author = $derived(!accessLost && !!saved?.capabilities.author_briefings);
  // A former owner keeps their draft on screen, locked, rather than losing it.
  const showsDefinition = $derived(!!saved?.capabilities.author_briefings);
  const canGenerate = $derived(author && saved?.capabilities.generate_briefings !== false);
  const held = $derived(!!saved?.held);
  const allUsers = $derived(target?.system_key === 'all_users');
  const groupLabel = $derived(target?.label ?? group);

  const inBlocks = $derived(content.mode === 'blocks');
  const unsupported = $derived(
    blocks.flatMap((b) => b.sources).filter((s) => !GROUP_SOURCE_KINDS.includes(s.kind)),
  );
  const awaiting = $derived(audience?.sources.filter((s) => !s.approved) ?? []);
  // What stops this briefing running, in the order an owner would fix it.
  const blocker = $derived.by(() => {
    if (unsupported.length) return 'Remove the sources a group briefing cannot use.';
    if (!inBlocks && !content.prompt.trim()) return 'Add instructions for each edition.';
    if (inBlocks && !blocks.some((b) => b.sources.length))
      return 'Add at least one block with a source.';
    if (awaiting.length) return 'Every shared personal source needs its owner’s approval.';
    if (content.personalInformation && !content.acknowledged)
      return 'Confirm the instructions may be shared with this audience.';
    return '';
  });
  // Publishing needs the briefing on. A preview does not.
  const publishBlocker = $derived.by(() => {
    if (blocker) return blocker;
    if (held)
      return 'Preview is private and sends nothing. Generate now is off while an administrator has this briefing paused.';
    if (!schedule.enabled)
      return 'Preview is private and sends nothing. Turn the briefing on to use Generate now.';
    return '';
  });

  function memberName(id: string): string {
    return memberOptions.find((m) => m.value === id)?.label ?? id;
  }

  // Sources for written instructions come as a flat list, so each is a row of
  // its own, named by what it is.
  function toBlocks(generation: GroupBriefingGeneration, mode: 'prompt' | 'blocks') {
    const listed =
      mode === 'blocks'
        ? (generation.blocks ?? [])
        : (generation.inputs ?? []).map((source) => ({
            title: sourceKindLabel(source.kind),
            directive: '',
            render_mode: 'synthesis',
            options: {},
            sources: [source],
          }));
    sourceKeys.clear();
    return listed.map((b, position): BriefingBlock => ({
      ...b,
      id: ++localId,
      briefing_name: name,
      position,
      directive: b.directive ?? '',
      sources: b.sources.map((s, index) => {
        const id = ++localId;
        sourceKeys.set(id, s.id);
        return { ...s, id, position: index, enabled: true };
      }),
    }));
  }

  function toPayload(
    nextSchedule: Schedule,
    nextContent: Content,
    nextBlocks: BriefingBlock[],
  ): GroupBriefingPayload {
    const shaped = nextBlocks.map((b) => ({
      title: b.title,
      directive: b.directive || null,
      render_mode: b.render_mode,
      options: b.options,
      sources: b.sources.map((s) => ({
        id: sourceKeys.get(s.id) ?? `source-${crypto.randomUUID()}`,
        kind: s.kind,
        config: s.config,
      })),
    }));
    return {
      name,
      title: nextSchedule.title.trim(),
      cron: nextSchedule.cron.trim(),
      timezone: nextSchedule.timezone.trim(),
      channel: nextSchedule.channel,
      excluded_user_ids: nextSchedule.excluded,
      revision: saved?.revision ?? 0,
      enabled: nextSchedule.enabled,
      generation_mode: nextContent.mode,
      generation: {
        version: 1,
        contains_personal_information: nextContent.personalInformation,
        audience_acknowledged: nextContent.personalInformation && nextContent.acknowledged,
        ...(nextContent.mode === 'prompt'
          ? {
              prompt: nextContent.prompt,
              research: {
                enabled: nextContent.researchEnabled,
                prompt: nextContent.researchPrompt,
              },
              inputs: shaped.flatMap((b) => b.sources),
            }
          : { blocks: shaped }),
      },
    };
  }

  function adopt(definition: GroupBriefingDefinition) {
    saved = definition;
    onTitle?.(definition.title || derivedTitle(name));
    schedule = {
      title: definition.title,
      cron: definition.cron,
      timezone: definition.timezone,
      channel: definition.channel,
      excluded: definition.excluded_user_ids ?? [],
      enabled: definition.enabled,
    };
    const generation = definition.generation ?? { version: 1 };
    const mode = definition.generation_mode ?? 'prompt';
    content = {
      mode,
      prompt: generation.prompt ?? '',
      researchEnabled: generation.research?.enabled ?? false,
      researchPrompt: generation.research?.prompt ?? '',
      personalInformation: generation.contains_personal_information ?? false,
      acknowledged: generation.audience_acknowledged ?? false,
    };
    blocks = toBlocks(generation, mode);
  }

  /** Save the definition with one part changed. It throws a refusal, for the
   *  dialog that asked to show with the draft still in it. */
  async function store(change: {
    schedule?: Schedule;
    content?: Content;
    blocks?: BriefingBlock[];
  }) {
    const payload = toPayload(
      change.schedule ?? schedule,
      change.content ?? content,
      change.blocks ?? blocks,
    );
    let result: GroupBriefingDefinition;
    try {
      result = await saveGroupBriefing(group, payload, name);
    } catch (e) {
      const status = (e as { status?: number })?.status;
      if (status === 403 || status === 404) {
        accessLost = true;
        throw new Error('You can no longer edit this briefing.', { cause: e });
      }
      throw e;
    }
    adopt(result);
    briefingsRefreshNonce.update((n) => n + 1);
    // The save landed, so a failed read of the audience is not the dialog's.
    try {
      audience = await getBriefingAudience(group, name);
    } catch (e) {
      fail(e);
    }
  }

  async function saveSchedule() {
    if (scheduleDraft) await store({ schedule: scheduleDraft });
  }
  async function saveContent() {
    if (contentDraft) await store({ content: contentDraft });
  }
  async function saveBlocks(_name: string, next: BriefingBlock[]) {
    if (inBlocks && !next.length)
      throw new Error(
        'A briefing built from blocks needs at least one. Add another first, or switch to written instructions under Options.',
      );
    await store({ blocks: next });
  }
  async function toggle() {
    switching = true;
    try {
      await store({ schedule: { ...schedule, enabled: !schedule.enabled } });
    } catch (e) {
      if (!accessLost) notifyError((e as Error)?.message || 'Could not save the schedule.');
    } finally {
      switching = false;
    }
  }

  const contentProblem = $derived.by(() => {
    const next = contentDraft;
    if (!next) return '';
    if (next.mode === 'blocks' && !blocks.length)
      return 'Add a source first. Each source becomes a block when you switch.';
    if (next.mode === 'prompt' && !next.prompt.trim()) return 'Write the instructions.';
    if (next.mode === 'prompt' && next.researchEnabled && !next.researchPrompt.trim())
      return 'Say what to research, or turn it off.';
    return '';
  });

  // A refusal of access is a lasting state, shown in place; anything else is
  // feedback about the action that just failed.
  function fail(e: unknown) {
    const status = (e as { status?: number })?.status;
    if (status === 403 || status === 404) accessLost = true;
    else notifyError((e as Error)?.message || 'That did not work. Try again.');
  }

  async function load() {
    loading = true;
    if (!saved) onTitle?.('');
    try {
      const fresh = await getGroupBriefing(group, name);
      adopt(fresh);
      const author = fresh.capabilities.author_briefings;
      const [aud, res, members, history] = await Promise.all([
        author ? getBriefingAudience(group, name) : Promise.resolve(null),
        getBriefingResources(group).catch(() => resources),
        author ? getGroup(group) : Promise.resolve(null),
        author ? getGroupBriefingRuns(group, name) : Promise.resolve(null),
      ]);
      audience = aud ?? {
        member_count: target?.member_count ?? 0,
        deliverable: 0,
        excluded: 0,
        muted: 0,
        missing_destination: 0,
        sources: fresh.source_approvals ?? [],
      };
      resources = res;
      if (members)
        memberOptions = members.members.map((m) => ({
          value: m.user_id,
          label: m.display_name || m.user_id,
        }));
      if (history) {
        runs = history.items;
        runsTotal = history.total;
        await loadDeliveries();
      }
    } catch (e) {
      fail(e);
      if (!saved && accessLost) onTitle?.(null);
    } finally {
      loading = false;
    }
  }

  async function loadDeliveries() {
    const published = runs
      .filter((r) => r.mode === 'publish' && r.state === 'published')
      .slice(0, 5);
    const results = await Promise.allSettled(
      published.map((r) => getGroupBriefingDelivery(group, name, r.id)),
    );
    deliveries = Object.fromEntries(
      published.flatMap((r, i) => {
        const result = results[i];
        return result.status === 'fulfilled' ? [[r.id, result.value]] : [];
      }),
    );
  }

  // A refusal stays in the approval dialog; losing access closes it, since the
  // editor behind it is replaced by the access-lost notice.
  async function settleApproval(change: (approval: BriefingSourceApproval) => Promise<unknown>) {
    if (!reviewing) return;
    busy = true;
    try {
      await change(reviewing);
      reviewing = null;
      await load();
    } catch (e) {
      const status = (e as { status?: number })?.status;
      if (status !== 403 && status !== 404) throw e;
      reviewing = null;
      fail(e);
    } finally {
      busy = false;
    }
  }
  function approve(resource: Record<string, unknown>) {
    return settleApproval((approval) => approveBriefingSource(group, name, approval, resource));
  }
  function revoke() {
    return settleApproval((approval) => revokeBriefingSource(group, name, approval));
  }

  async function run(kind: 'preview' | 'publish') {
    busy = true;
    try {
      const created = await runGroupBriefing(group, name, kind, crypto.randomUUID());
      runs = [created, ...runs];
      runsTotal += 1;
      void follow(created);
    } catch (e) {
      fail(e);
    } finally {
      busy = false;
    }
  }

  const unmounted = new AbortController();
  onDestroy(() => unmounted.abort());

  /** Follow a run the owner just started until it settles. The daemon ends it, so there is no deadline. */
  async function follow(started: GroupBriefingRun) {
    const { signal } = unmounted;
    pending = started;
    try {
      const settled = await waitForAnswer(
        (limits) => getGroupBriefingRun(group, name, started.id, limits),
        (next) => {
          runs = runs.map((r) => (r.id === next.id ? next : r));
          return ['queued', 'researching', 'generating'].includes(next.state) ? undefined : next;
        },
        { pollMs: 1500, signal },
      );
      pending = null;
      if (settled?.state === 'preview_ready') viewing = settled;
      if (settled?.state === 'published') await loadDeliveries();
    } catch (e) {
      if (signal.aborted) return;
      pending = null;
      fail(e);
    }
  }

  async function retry() {
    const target = retrying.target;
    retrying.cancel();
    if (!target) return;
    busy = true;
    try {
      const result = await retryGroupBriefingDelivery(
        group,
        name,
        target.id,
        !!deliveries[target.id]?.counts.uncertain,
      );
      notifySuccess(`${result.retried} deliveries queued from the saved edition.`);
      await loadDeliveries();
    } catch (e) {
      fail(e);
    } finally {
      busy = false;
    }
  }

  async function openRun(r: GroupBriefingRun) {
    try {
      viewing = await getGroupBriefingRun(group, name, r.id);
    } catch (e) {
      fail(e);
    }
  }

  const STATE_LABELS: Record<string, string> = {
    queued: 'Queued',
    researching: 'Researching',
    generating: 'Generating',
    preview_ready: 'Preview',
    published: 'Published',
    failed: 'Failed',
    superseded: 'Superseded',
    cancelled: 'Cancelled',
  };
  const STATE_VARIANTS: Record<string, 'neutral' | 'danger' | 'success' | 'info' | 'warn'> = {
    queued: 'info',
    researching: 'info',
    generating: 'info',
    preview_ready: 'neutral',
    published: 'success',
    failed: 'danger',
    superseded: 'neutral',
    cancelled: 'neutral',
  };
  function deliverySummary(r: GroupBriefingRun): string {
    if (r.mode === 'preview') return 'Private preview, sent to nobody';
    if (r.state === 'failed') return r.error_code ? r.error_code.replaceAll('_', ' ') : '';
    const d = deliveries[r.id];
    if (!d) return '';
    return Object.entries(d.counts)
      .map(([state, count]) => `${count} ${state}`)
      .join(' · ');
  }
  function runMenu(r: GroupBriefingRun): KebabItem[] {
    const items: KebabItem[] = [];
    if (r.state === 'published' && r.mode === 'publish')
      items.push({
        label: 'Read',
        href: `${base}/briefings/?group=${encodeURIComponent(group)}&briefing=${encodeURIComponent(name)}&run=${r.id}`,
      });
    if (r.state === 'preview_ready')
      items.push({ label: 'View preview', onSelect: () => openRun(r) });
    const d = deliveries[r.id];
    if (d && (d.counts.failed || d.counts.uncertain))
      items.push({ label: 'Retry failed deliveries', onSelect: () => retrying.ask(r) });
    return items;
  }
  function approvalStatus(a: BriefingSourceApproval): {
    label: string;
    variant: 'success' | 'warn' | 'neutral';
  } {
    if (a.approved) return { label: 'Approved', variant: 'success' };
    if (a.owner_id === me) return { label: 'Needs your approval', variant: 'warn' };
    return { label: `Waiting for ${memberName(a.owner_id)}`, variant: 'neutral' };
  }
  function ownerName(id: string): string {
    if (id === me) return 'Your';
    return `${memberName(id)}’s`;
  }

  // What the page's Delete acts on.
  export function deletion(): { revision: number; title: string; enabled: boolean } | null {
    if (!author || !saved || saved.deleted) return null;
    return {
      revision: saved.revision,
      title: saved.title || derivedTitle(name),
      enabled: saved.enabled,
    };
  }

  const editionColumns: DataTableColumn<GroupBriefingRun>[] = [
    {
      key: 'date',
      label: 'Edition',
      value: (r) =>
        formatDateTime(r.published_at || r.created_at || '', {
          dateStyle: 'medium',
          timeStyle: 'short',
        }),
      primary: true,
      width: '13rem',
    },
    { key: 'state', label: 'State', value: runState, width: '8rem', cardHidden: true },
    { key: 'delivery', label: 'Delivery', value: deliverySummary, cardHidden: true },
    {
      key: 'actions',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ];
  function runState(r: GroupBriefingRun): string {
    return STATE_LABELS[r.state] ?? r.state;
  }

  export function duplicateSource(): DuplicateSource {
    return {
      name,
      title: schedule.title,
      cron: schedule.cron,
      timezone: schedule.timezone,
      channel: schedule.channel,
      excluded_user_ids: schedule.excluded,
      mode: content.mode,
      prompt: content.prompt,
      research: { enabled: content.researchEnabled, prompt: content.researchPrompt },
      containsPersonalInformation: content.personalInformation,
      blocks: blocks.map((b) => ({
        title: b.title,
        directive: b.directive || null,
        render_mode: b.render_mode,
        options: b.options,
        sources: b.sources.map((s) => ({ kind: s.kind, config: s.config, enabled: s.enabled })),
      })),
    };
  }

  const templatesForGroup = $derived([
    ...templates.filter((t) => t.block.sources.every((s) => GROUP_SOURCE_KINDS.includes(s.kind))),
    {
      id: 'group-notebook',
      label: 'Group notebook',
      description: "This group's notebook.",
      block: {
        title: 'Group notebook',
        directive: '',
        render_mode: 'structured',
        options: {},
        sources: [{ kind: 'group_memory', config: {} }],
      },
    },
  ]);

  // Mounted per briefing (the page keys it), so this loads once.
  $effect(() => {
    untrack(() => void load());
  });
</script>

<LoadState
  loading={loading && !saved}
  error={saved || accessLost ? null : 'Could not load this briefing.'}
  onRetry={() => void load()}
>
  {#if !saved}
    <EmptyState
      title="Briefing not found"
      actionLabel="New briefing"
      actionHref={briefingSettingsUrl({ kind: 'new' })}
    >
      There is no such group briefing, or it is not available to you. Your briefings are in the
      list.
    </EmptyState>
  {:else}
    {#if accessLost}
      <Alert title="You can no longer edit this briefing" variant="danger">
        Its group, or your role in the group, has changed. Reload to see what you can still do.
      </Alert>
    {/if}

    {#if showsDefinition}
      <ScheduleCard
        cron={schedule.cron}
        timezone={schedule.timezone}
        enabled={schedule.enabled}
        {held}
        disabled={busy || accessLost}
        {switching}
        alerts={scheduleAlerts}
        facts={scheduleFacts}
        onToggle={() => void toggle()}
        onEdit={() => (scheduleDraft = { ...schedule, excluded: [...schedule.excluded] })}
      />

      {#if !inBlocks}
        <Card
          title="Content"
          description="The model writes each edition from these instructions and the sources below."
          actions={editContent}
        >
          <dl class="texts">
            <dt>Instructions</dt>
            <dd>{content.prompt || 'None yet'}</dd>
            {#if content.researchEnabled}
              <dt>Researched on the web first</dt>
              <dd>{content.researchPrompt}</dd>
            {/if}
          </dl>
          {@render personalNote()}
        </Card>
      {/if}

      {#key `${group}/${name}`}
        <BlockBuilder
          title={inBlocks ? 'Content' : 'Sources'}
          description={inBlocks
            ? 'Each block is gathered from its own sources, in this order.'
            : 'Optional. What the model reads besides the instructions.'}
          extraActions={inBlocks ? editContent : undefined}
          empty={inBlocks
            ? 'No blocks yet. Add a block to start this briefing.'
            : 'No sources. The instructions work alone.'}
          sourcesOnly={!inBlocks}
          disabled={busy || accessLost}
          briefingName={name}
          {blocks}
          templates={templatesForGroup}
          sourceKinds={GROUP_SOURCE_KINDS}
          {browseOptions}
          rssOptions={[]}
          {sharedBlockOptions}
          feedsAvailable={false}
          callerSaves
          allowSourceDisable={false}
          copiesAsIs
          userId={me}
          newsletterAddresses={newsletterAddresses(identity.user.contact, { own: false })}
          fileOptions={resources.files}
          calendarOptions={resources.calendars}
          onChange={saveBlocks}
        >
          {#snippet alerts()}
            {#if unsupported.length}
              <Alert title="Some sources cannot be used by a group">
                Remove {unsupported.map((s) => sourceLabel(s)).join(', ')}, or replace them with a
                personal file or calendar that its owner shares.
              </Alert>
            {/if}
            {#if inBlocks}{@render personalNote()}{/if}
          {/snippet}
        </BlockBuilder>
      {/key}
    {/if}

    <Card title={author ? 'Audience and sharing' : 'Your shared sources'}>
      {#if author && audience}
        <p class="summary">
          {#if schedule.channel === 'in_app'}
            {audience.member_count - audience.excluded} of {audience.member_count} members are notified
            in Briefings{#if audience.excluded}, {audience.excluded} excluded{/if}.
          {:else}
            {audience.deliverable} of {audience.member_count} members get it by {channelLabel(
              schedule.channel,
            ).toLowerCase()}{#if audience.excluded}, {audience.excluded} excluded{/if}{#if audience.muted},
              {audience.muted} muted{/if}{#if audience.missing_destination},
              {audience.missing_destination} without an address{/if}.
          {/if}
          <span class="caption">
            {allUsers
              ? 'Everyone on this installation, including people who join later, can read past editions.'
              : 'Current and future members can read past editions.'}
          </span>
        </p>
      {:else if !author}
        <p class="caption">
          Only the group's owners can change this briefing. You can review the sources you share
          with it.
        </p>
      {/if}
      {#if audience?.sources.length}
        <ul class="divided-list">
          {#each audience.sources.filter((a) => author || a.owner_id === me) as approval (approval.source_id)}
            {@const status = approvalStatus(approval)}
            {@const calendar = approval.resource.kind === 'personal_calendar'}
            <li class="source">
              <div class="source-text">
                <span class="source-name">
                  <span class="title-card"
                    >{ownerName(approval.owner_id)}
                    {calendar ? 'calendar' : 'file'}: {contributionLabel(
                      approval.resource,
                      resources.calendars,
                    )}</span
                  >
                  <Badge variant={status.variant} size="sm">{status.label}</Badge>
                </span>
                <span class="caption"
                  >{calendar
                    ? `Events: ${calendarDisclosure(approval.resource.config)}`
                    : 'Whole file'}</span
                >
              </div>
              {#if approval.owner_id === me && !accessLost}
                <Button size="sm" variant="secondary" onclick={() => (reviewing = approval)}
                  >{approval.approved ? 'Manage' : 'Review'}</Button
                >
              {/if}
            </li>
          {/each}
        </ul>
      {:else if author}
        <p class="caption">No personal sources. Nothing private is shared with this group.</p>
      {/if}
    </Card>

    {#if author}
      <Card title="Editions">
        {#snippet actions()}
          <Button
            size="sm"
            variant="secondary"
            onclick={() => run('preview')}
            disabled={!canGenerate || !!blocker || busy || !!pending}>Preview</Button
          >
          <Button
            size="sm"
            variant="secondary"
            onclick={() => run('publish')}
            disabled={!canGenerate || !!publishBlocker || busy || !!pending}>Generate now</Button
          >
        {/snippet}
        <p class="caption">
          {publishBlocker ||
            'Preview is private and sends nothing. Generate now publishes a new edition to members.'}
        </p>
        {#if runs.length}
          <DataTable
            columns={editionColumns}
            rows={runs}
            rowKey={(r) => r.id}
            cell={editionCell}
            label="Editions"
            bleed
            cards
          />
          {#if runs.length < runsTotal}<p class="caption">
              Showing the latest {runs.length} of {runsTotal}.
            </p>{/if}
        {:else}
          <EmptyState size="sm">No editions yet.</EmptyState>
        {/if}
      </Card>
    {/if}
  {/if}
</LoadState>

{#snippet editContent()}
  <Button
    variant="secondary"
    size="sm"
    disabled={busy || accessLost}
    onclick={() => (contentDraft = { ...content })}>{inBlocks ? 'Options' : 'Edit'}</Button
  >
{/snippet}

{#snippet personalNote()}
  {#if content.personalInformation}
    <p class="caption">
      {content.acknowledged
        ? 'The instructions include personal information, shared with everyone who can read this briefing.'
        : 'The instructions include personal information, and sharing them is not agreed yet.'}
    </p>
  {/if}
{/snippet}

{#snippet scheduleAlerts()}
  {#if schedule.enabled && !held && blocker}
    <Alert title="This briefing cannot run yet" variant="warn">{blocker}</Alert>
  {/if}
{/snippet}

{#snippet scheduleFacts()}
  <dt>Delivery</dt>
  <dd>{channelLabel(schedule.channel)}, and readable in Briefings</dd>
  {#if schedule.excluded.length}
    <dt>Excluded</dt>
    <dd>{schedule.excluded.map(memberName).join(', ')}</dd>
  {/if}
  <dt>Title</dt>
  <dd>{schedule.title || derivedTitle(name)}</dd>
{/snippet}

{#snippet runBadge(r: GroupBriefingRun)}
  <Badge variant={STATE_VARIANTS[r.state] ?? 'neutral'} size="sm">{runState(r)}</Badge>
{/snippet}

{#snippet editionCell(r: GroupBriefingRun, col: DataTableColumn<GroupBriefingRun>)}
  {#if col.key === 'date'}
    <span class="edition-name">
      <span class="title-card">{col.value(r)}</span>
      <span class="card-only">{@render runBadge(r)}</span>
    </span>
    {#if deliverySummary(r)}<p class="caption card-only">{deliverySummary(r)}</p>{/if}
  {:else if col.key === 'state'}
    {@render runBadge(r)}
  {:else if col.key === 'delivery'}
    <span class="muted">{deliverySummary(r)}</span>
  {:else if runMenu(r).length}
    <KebabMenu items={runMenu(r)} ariaLabel="Edition actions" />
  {/if}
{/snippet}

{#if scheduleDraft}
  {@const draft = scheduleDraft}
  <FormModal
    open={true}
    title="Edit schedule and delivery"
    width="480px"
    canSubmit={!!draft.cron.trim() && !!draft.timezone.trim()}
    onSubmit={saveSchedule}
    onCancel={() => (scheduleDraft = null)}
  >
    <FormStack>
      <Field label="Title" hint="Shown on every edition, followed by its date.">
        <Input bind:value={draft.title} placeholder={derivedTitle(name)} />
      </Field>
      <FormGrid min="12rem">
        <CronField bind:value={draft.cron} error={draft.cron.trim() ? '' : 'Choose a schedule.'} />
        <Field
          label="Timezone"
          hint="One schedule for everyone in the group."
          error={draft.timezone.trim() ? '' : 'Enter a timezone, such as Europe/Berlin.'}
        >
          <Input bind:value={draft.timezone} />
        </Field>
      </FormGrid>
      <Field
        label="Delivery"
        hint="Each member receives it at their own address for this channel. Every edition is also readable in Briefings."
      >
        <Select
          value={draft.channel}
          options={channels.map((c) => ({ value: c, label: channelLabel(c) }))}
          onValueChange={(v) => (draft.channel = v)}
          ariaLabel="Delivery"
          fullWidth
        />
      </Field>
      <Field
        label="Excluded members"
        hint="Excluded members get no copies or notifications of this briefing, but can still read its editions."
      >
        <MultiSelect
          value={draft.excluded}
          options={[
            ...memberOptions,
            ...draft.excluded
              .filter((id) => !memberOptions.some((m) => m.value === id))
              .map((id) => ({ value: id, label: `${id} (left the group)` })),
          ]}
          onValueChange={(next) => (draft.excluded = next)}
          placeholder="Nobody excluded. Search members…"
          chips="below"
          ariaLabel="Excluded members"
        />
      </Field>
    </FormStack>
  </FormModal>
{/if}

{#if contentDraft}
  {@const draft = contentDraft}
  <FormModal
    open={true}
    title={inBlocks ? 'Content options' : 'Edit content'}
    width="640px"
    canSubmit={!contentProblem}
    onSubmit={saveContent}
    onCancel={() => (contentDraft = null)}
  >
    <FormStack>
      <OptionCards
        options={[
          {
            value: 'prompt',
            title: 'Write instructions',
            description: 'The model writes each edition from your instructions and any sources.',
          },
          {
            value: 'blocks',
            title: 'Build from blocks',
            description: 'Ordered sections, each from its own sources, as in personal briefings.',
          },
        ]}
        bind:value={draft.mode}
        label="How the content is made"
      />
      {#if draft.mode === 'prompt'}
        <Field
          label="Instructions"
          hint="Used to write each edition. Never sent to public research."
        >
          <TextArea rows={5} bind:value={draft.prompt} />
        </Field>
        <Field
          label="Research the web first"
          checkbox
          hint="A separate step reads public pages before the edition is written. It never sees the group's notebook, files or anyone's personal sources."
        >
          <Checkbox bind:checked={draft.researchEnabled} />
        </Field>
        {#if draft.researchEnabled}
          <Field
            label="What to research"
            hint="Sent to the research step, so keep anything private out of it."
          >
            <TextArea rows={3} bind:value={draft.researchPrompt} />
          </Field>
        {/if}
      {/if}
      <Field
        label="The instructions include personal information"
        checkbox
        hint="Instructions are shared with the same audience as the sources. Nothing detects personal information for you."
      >
        <Checkbox bind:checked={draft.personalInformation} />
      </Field>
      {#if draft.personalInformation}
        <Field
          label="I agree to share them with everyone who can read this briefing, now and later"
          checkbox
        >
          <Checkbox bind:checked={draft.acknowledged} />
        </Field>
      {/if}
      {#if contentProblem}<p class="caption">{contentProblem}</p>{/if}
    </FormStack>
  </FormModal>
{/if}

{#if reviewing}
  <SourceApprovalDialog
    approval={reviewing}
    userId={me}
    {groupLabel}
    memberCount={audience?.member_count ?? target?.member_count ?? 0}
    {allUsers}
    channel={schedule.channel}
    files={resources.files}
    calendars={resources.calendars}
    onApprove={approve}
    onRevoke={revoke}
    onClose={() => (reviewing = null)}
  />
{/if}

{#if viewing}
  <Modal
    open={true}
    variant="viewer"
    title={viewing.mode === 'preview' ? 'Preview' : (viewing.subject ?? schedule.title)}
    onOpenChange={(open) => {
      if (!open) viewing = null;
    }}
  >
    <BriefingEdition
      showMetadata={false}
      preview
      edition={{
        id: viewing.id,
        briefing_name: name,
        subject: viewing.subject ?? schedule.title,
        body_md: viewing.body_md,
        document: viewing.document ?? null,
        read_at: null,
        generated_at: viewing.published_at || viewing.created_at || '',
        task_id: null,
        delivered_to: [],
      }}
    />
  </Modal>
{/if}

{#if retrying.target}
  <ConfirmDialog
    bind:open={retrying.open}
    title="Retry failed deliveries"
    message={deliveries[retrying.target.id]?.counts.uncertain
      ? 'Are you sure you want to resend this edition where delivery failed or is uncertain? An uncertain delivery may already have arrived, so those members could get it twice.'
      : 'Are you sure you want to resend this edition where delivery failed? Nothing is generated again.'}
    confirmLabel="Retry"
    confirmVariant="primary"
    onConfirm={retry}
  />
{/if}

<style>
  .texts {
    margin: 0;
  }
  .texts dt {
    color: var(--text-muted);
  }
  .texts dt:not(:first-child) {
    margin-top: var(--space-3);
  }
  .texts dd {
    margin: var(--space-1) 0 0;
    max-width: 65ch;
    white-space: pre-line;
    overflow-wrap: anywhere;
  }
  .summary {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }
  .source {
    display: flex;
    align-items: center;
    gap: var(--space-3);
  }
  .source-text {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    flex: 1;
    min-width: 0;
  }
  .source-name,
  .edition-name {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-1) var(--space-2);
    overflow-wrap: anywhere;
  }
</style>
