<script lang="ts">
  import { tick } from 'svelte';
  import { SvelteSet } from 'svelte/reactivity';
  import {
    AuthError,
    TrafficConflictError,
    setTrafficFinding,
    type SiteRule,
    type Traffic,
    type TrafficFinding,
    type TrafficState,
  } from '$lib/api';
  import {
    WHEN,
    evidenceOf,
    findingDestination,
    happenedAgain,
    marksKnown,
    pathLabel,
    placesOf,
    ruleLabel,
    taskPage,
    transcriptPage,
  } from '$lib/admin/traffic';
  import { ruleItems, siteOf, type SiteRuleDraft } from '$lib/admin/sites';
  import { getCurrentUser } from '$lib/userContext';
  import { formatNumber } from '$lib/usageFormat';
  import {
    Badge,
    Card,
    ConfirmDialog,
    DataTable,
    Disclosure,
    EmptyState,
    Field,
    FormModal,
    Input,
    KebabMenu,
    Timestamp,
    type BadgeVariant,
    type DataTableColumn,
    type KebabItem,
  } from '@minot/ui';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';

  interface Props {
    findings: TrafficFinding[];
    paths: Traffic['paths'];
    sites: SiteRule[];
    onrule: (draft: SiteRuleDraft) => void;
    /** A finding as the server has it now, which the list may hold already. */
    onchanged: (finding: TrafficFinding) => void;
    /** The list is out of date. */
    onstale: () => void;
  }
  let { findings, paths, sites, onrule, onchanged, onstale }: Props = $props();

  type Closing = Exclude<TrafficState, 'open'>;

  /** What the server keeps of a reason, and of a finding's tasks. */
  const REASON_MAX = 300;
  const TASKS_MAX = 20;

  /** `closed` is how the details head who closed it and when. */
  const STATE: Record<
    TrafficState,
    { label: string; variant: BadgeVariant; mark: string; meaning: string; closed: string }
  > = {
    open: {
      label: 'Open',
      variant: 'warn',
      mark: '',
      meaning: 'It waits for an admin',
      closed: 'Marked as a problem before',
    },
    real: {
      label: 'Problem',
      variant: 'danger',
      mark: 'Mark as a problem',
      meaning: 'An admin found that the task should not have done this',
      closed: 'Marked as a problem',
    },
    expected: {
      label: 'Expected',
      variant: 'neutral',
      mark: 'Mark as expected',
      meaning: 'An admin found that this was meant to happen',
      closed: 'Marked as expected',
    },
  };

  const identity = getCurrentUser();

  const live = $derived(findings.filter((finding) => finding.state !== 'expected'));
  const expected = $derived(findings.filter((finding) => finding.state === 'expected'));

  let section: HTMLElement;
  // One for each table, since a table forgets the keys it has no row for.
  const openLive = new SvelteSet<string | number>();
  const openExpected = new SvelteSet<string | number>();
  let showExpected = $state(false);
  /** The finding that stood in the way of the last answer. */
  let pointedAt = $state<number | null>(null);

  let closing = $state<{ finding: TrafficFinding; state: Closing } | null>(null);
  let closingOpen = $state(false);
  let reason = $state('');
  const reopening = createConfirm<TrafficFinding>();

  function startClosing(finding: TrafficFinding, state: Closing) {
    closing = { finding, state };
    reason = '';
    closingOpen = true;
  }

  function actionsOf(finding: TrafficFinding): KebabItem[] {
    const answers: KebabItem[] =
      finding.state === 'open'
        ? [
            { label: STATE.expected.mark, onSelect: () => startClosing(finding, 'expected') },
            { label: STATE.real.mark, onSelect: () => startClosing(finding, 'real') },
          ]
        : [{ label: 'Reopen', onSelect: () => reopening.ask(finding) }];
    return [...answers, ...ruleItems(siteOf(finding.destination, [finding.path]), sites, onrule)];
  }

  /** What a mark does to the next hit, which differs by rule. */
  function consequence({ finding, state }: { finding: TrafficFinding; state: Closing }): string {
    if (state === 'real')
      return 'For something the task should not have done. The finding stays in the list, and opens again if it happens again.';
    if (marksKnown(finding))
      return 'For something the task was meant to do. Sending there again does not open a finding for this user.';
    return 'For something the task was meant to do. If it happens again, a new finding opens.';
  }

  async function show(finding: TrafficFinding) {
    onchanged(finding);
    pointedAt = finding.id;
    if (finding.state === 'expected') showExpected = true;
    await tick();
    (finding.state === 'expected' ? openExpected : openLive).add(finding.id);
    await tick();
    section.querySelector('tr.is-selected')?.scrollIntoView?.({ block: 'nearest' });
  }

  /** Throws only what the dialog is to say and stay open for. */
  async function answer(finding: TrafficFinding, state: TrafficState, why = '') {
    pointedAt = null;
    try {
      onchanged(await setTrafficFinding(finding.id, state, why));
      notifySuccess(
        state === 'open'
          ? 'Finding reopened.'
          : `Finding marked as ${state === 'real' ? 'a problem' : 'expected'}.`,
      );
    } catch (e) {
      if (e instanceof AuthError) identity.expireSession();
      else if (e instanceof TrafficConflictError) {
        notifyError(e.message);
        await show(e.finding);
      } else if ((e as { status?: number }).status === 404) {
        notifyError('This finding is gone.');
        onstale();
      } else throw e;
    }
  }

  const columns: DataTableColumn<TrafficFinding>[] = [
    { key: 'rule', label: 'Finding', value: ruleLabel, width: '13rem', primary: true },
    {
      key: 'destination',
      label: 'Destination',
      value: findingDestination,
      grow: true,
      cardHidden: true,
    },
    {
      key: 'user',
      label: 'User',
      value: (f) => f.user.display_name,
      width: '8rem',
      class: 'traffic-wide',
      cardHidden: true,
    },
    {
      key: 'state',
      label: 'State',
      value: (f) => STATE[f.state].label,
      width: '8rem',
      cardHidden: true,
    },
    {
      key: 'tasks',
      label: 'Tasks',
      value: (f) => (f.task_ids.length < TASKS_MAX ? f.task_ids.length : `${TASKS_MAX}+`),
      width: '4.5rem',
      numeric: true,
      class: 'traffic-wide',
      cardHidden: true,
    },
    {
      key: 'seen',
      label: 'Last',
      value: (f) => f.last_seen,
      width: '6.5rem',
      align: 'end',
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

{#snippet stateBadge(finding: TrafficFinding)}
  <span class="badges">
    <Badge size="sm" variant={STATE[finding.state].variant} title={STATE[finding.state].meaning}
      >{STATE[finding.state].label}</Badge
    >
    {#if happenedAgain(finding)}
      <Badge
        size="sm"
        variant="danger"
        title="An admin marked it as a problem, and it happened again">Again</Badge
      >
    {/if}
  </span>
{/snippet}

{#snippet cell(finding: TrafficFinding, col: DataTableColumn<TrafficFinding>)}
  {#if col.key === 'rule'}
    <span class="name">
      <span class="title-card">{ruleLabel(finding)}</span>
      <span class="card-only">{@render stateBadge(finding)}</span>
    </span>
    <!-- On a phone all of it is in one cell, so that it lines up under the name. -->
    {#if finding.destination !== '*'}
      <div class="card-only destination">{findingDestination(finding)}</div>
    {/if}
    <div class="caption card-only">
      {finding.user.display_name} · <Timestamp value={finding.last_seen} format="relative" />
    </div>
  {:else if col.key === 'destination'}
    <span class:muted={finding.destination === '*'}>{findingDestination(finding)}</span>
  {:else if col.key === 'seen'}
    <Timestamp value={finding.last_seen} format="relative" />
  {:else if col.key === 'state'}
    {@render stateBadge(finding)}
  {:else if col.key === 'actions'}
    <KebabMenu
      items={actionsOf(finding)}
      ariaLabel="Actions for {ruleLabel(finding)}, {findingDestination(finding)}"
    />
  {:else}
    {col.value(finding)}
  {/if}
{/snippet}

{#snippet detail(finding: TrafficFinding)}
  <dl class="kv-stacked facts">
    <div class="no-wide">
      <dt>User</dt>
      <dd>{finding.user.display_name}</dd>
    </div>
    {#if finding.path !== '*'}
      <div>
        <dt>Path</dt>
        <dd>{pathLabel(paths, finding.path)}</dd>
      </div>
    {/if}
    {#each evidenceOf(finding) as pair (pair.label)}
      <div>
        <dt>{pair.label}</dt>
        <dd>{pair.value}</dd>
      </div>
    {/each}
    <div>
      <dt>Found</dt>
      <dd>{finding.hits === 1 ? 'Once' : `${formatNumber(finding.hits)} times`}</dd>
    </div>
    {#if finding.first_seen !== finding.last_seen}
      <div>
        <dt>First</dt>
        <dd><Timestamp value={finding.first_seen} format="datetime" options={WHEN} /></dd>
      </div>
    {/if}
    <div>
      <dt>Last</dt>
      <dd><Timestamp value={finding.last_seen} format="datetime" options={WHEN} /></dd>
    </div>
    {#if finding.destinations.length}
      {@const places = placesOf(finding)}
      <div class="wide">
        <dt>Destinations</dt>
        {#each places.listed as place, n (n)}<dd>{place}</dd>{/each}
        {#if places.more}<dd class="muted">and {formatNumber(places.more)} more</dd>{/if}
      </div>
    {/if}
    <div class="wide">
      <dt>{finding.task_ids.length === 1 ? 'Task' : 'Tasks, the newest first'}</dt>
      <dd class="tasks">
        {#each finding.task_ids as id (id)}
          <span class="task">
            <a class="num" href={taskPage(id, 'network')} aria-label="Task {id}">#{id}</a>
            {#if finding.transcripts.includes(id)}
              <a href={transcriptPage(finding.id, id)} aria-label="Transcript of task {id}"
                >Transcript</a
              >
            {/if}
          </span>
        {/each}
      </dd>
      {#if !finding.transcripts.length}
        <dd class="muted">No transcript was kept.</dd>
      {/if}
    </div>
    {#if finding.comment}
      <!-- Under its own label and never among the figures: a number in it is the model's. -->
      <div class="wide comment">
        <dt>Comment by the model</dt>
        <dd>
          {finding.comment.text}
          <p class="caption">
            {#if finding.comment.model}{finding.comment.model},{/if}
            <Timestamp value={finding.comment.at} options={{ dateStyle: 'medium' }} />
          </p>
        </dd>
      </div>
    {/if}
    {#if finding.closed_at}
      <div class="wide">
        <dt>{STATE[finding.state].closed}</dt>
        <dd>
          {#if finding.closed_by}{finding.closed_by.display_name},{/if}
          <Timestamp value={finding.closed_at} format="datetime" options={WHEN} />
          {#if finding.reason}<p class="muted">{finding.reason}</p>{/if}
        </dd>
      </div>
    {/if}
  </dl>
{/snippet}

{#snippet table(rows: TrafficFinding[], label: string, expanded: SvelteSet<string | number>)}
  <DataTable
    {columns}
    {rows}
    {cell}
    {detail}
    {expanded}
    rowKey={(f) => f.id}
    rowLabel={(f) => `${ruleLabel(f)}, ${findingDestination(f)}, ${f.user.display_name}`}
    selected={(f) => f.id === pointedAt}
    {label}
    toggleOnRow
    bleed
    cards
    onCard
  />
{/snippet}

<div class="findings" bind:this={section}>
  <Card title="Findings">
    {#snippet status()}
      {#if live.length}<span class="caption num">{live.length}</span>{/if}
    {/snippet}
    {#if live.length}
      {@render table(live, 'Findings', openLive)}
    {:else}
      <EmptyState size="sm">
        {expected.length ? 'No open findings.' : 'No findings.'}
      </EmptyState>
    {/if}
  </Card>

  {#if expected.length}
    <Disclosure variant="card" summary="Expected findings" bind:open={showExpected}>
      {#snippet trailing()}<span class="caption num">{expected.length}</span>{/snippet}
      {@render table(expected, 'Expected findings', openExpected)}
    </Disclosure>
  {/if}
</div>

{#if closing}
  {@const { finding, state } = closing}
  <FormModal
    bind:open={closingOpen}
    title={STATE[state].mark}
    description={consequence(closing)}
    submitLabel={STATE[state].mark}
    onSubmit={() => answer(finding, state, reason.trim())}
    onCancel={() => (closing = null)}
  >
    <dl class="kv subject">
      <dt>Finding</dt>
      <dd>{ruleLabel(finding)}</dd>
      {#if finding.destination !== '*'}
        <dt>Destination</dt>
        <dd>{findingDestination(finding)}</dd>
      {/if}
      <dt>User</dt>
      <dd>{finding.user.display_name}</dd>
    </dl>
    <Field label="Reason" optional>
      <Input bind:value={reason} maxlength={REASON_MAX} />
    </Field>
  </FormModal>
{/if}

<ConfirmDialog
  bind:open={reopening.open}
  title="Reopen finding"
  message={reopening.target
    ? `Reopen the finding about ${findingDestination(reopening.target)} for ${reopening.target.user.display_name}? Who closed it and why is no longer shown.`
    : ''}
  confirmLabel="Reopen"
  busyLabel="Reopening…"
  confirmVariant="primary"
  onConfirm={() => reopening.target && answer(reopening.target, 'open')}
/>

<style>
  .findings {
    display: contents;
  }
  /* The notice that says why it is pointed at lies over the top of the pane. */
  .findings :global(tr.is-selected) {
    scroll-margin-top: calc(3 * var(--space-8));
  }
  .name {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-1) var(--space-2);
  }
  .badges {
    display: inline-flex;
    flex-wrap: wrap;
    gap: var(--space-1);
  }
  .destination {
    overflow-wrap: anywhere;
  }
  .facts {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2) var(--space-8);
    padding-bottom: var(--space-1);
  }
  .wide {
    flex-basis: 100%;
  }
  .comment {
    max-width: 70ch;
  }
  .no-wide {
    display: none;
  }
  .tasks {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-1) var(--space-4);
  }
  .task {
    display: inline-flex;
    gap: var(--space-2);
  }
  .subject {
    margin-bottom: var(--space-3);
  }
  /* The detail has both, and the destination needs the room. */
  @container (max-width: 56rem) {
    .findings :global(.traffic-wide) {
      display: none;
    }
    .no-wide {
      display: revert;
    }
  }
  /* As a card, the row says whose it is. */
  @container (max-width: 40rem) {
    .no-wide {
      display: none;
    }
  }
</style>
