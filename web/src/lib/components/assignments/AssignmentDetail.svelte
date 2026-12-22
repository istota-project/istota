<script lang="ts">
  /**
   * One assignment's page, after the task page skeleton: a header with its state and the
   * steering, then what needs the user (a proposed completion, steps handed to them),
   * then the rest. The prose a wake wrote (summaries, hand-off steps, evidence) and the
   * charter go through the untrusted markdown renderer, as a mail body does, since they may
   * quote a page or a mail: no inline images, and a labelled link names where it goes.
   * Short fields (items, reports, commitments) stay text nodes.
   */
  import { base } from '$app/paths';
  import {
    abandonAssignment,
    AuthError,
    completeAssignment,
    completeAssignmentHandoff,
    confirmAssignmentItem,
    isServerActionPath,
    noteAssignment,
    pauseAssignment,
    reopenAssignment,
    resumeAssignment,
    sendBackAssignment,
    setAssignmentHomeRoom,
    topUpAssignment,
    wakeAssignment,
    type AssignmentDetail,
    type AssignmentItem,
    type AssignmentTopUpResult,
  } from '$lib/api';
  import { CredentialAccessCard, NetworkAccessCard } from '$lib/components/settings';
  import { renderUntrustedMarkdown } from '$lib/markdown';
  import { invalidateNotificationCounts } from '$lib/stores/notifications';
  import {
    ASSIGNMENT_STATE_LABEL,
    ASSIGNMENT_STATE_VARIANT,
    firedByText,
    isFinished,
    itemStatus,
    outcomeText,
    proposesCompletion,
    statusLine,
    steering,
    usd,
    wakeDueText,
  } from '$lib/settings/assignmentState';
  import { getCurrentUser } from '$lib/userContext';
  import {
    Alert,
    Badge,
    Button,
    Card,
    ConfirmDialog,
    Disclosure,
    Field,
    Input,
    Meter,
    PageHeader,
    Select,
    TextArea,
    Timestamp,
    ToggleGroup,
  } from '@minot/ui';
  import { notifyError } from '@minot/ui/stores/notices';
  import { parseNumber } from '@minot/ui/ui/parse';

  let {
    detail,
    backHref,
    onChanged,
  }: {
    detail: AssignmentDetail;
    backHref: string;
    onChanged: () => void | Promise<void>;
  } = $props();

  const identity = getCurrentUser();

  const assignment = $derived(detail.assignment);
  const ledger = $derived(detail.ledger);
  const can = $derived(steering(assignment));
  const finished = $derived(isFinished(assignment.state));
  const wakeRunning = $derived(Boolean(detail.wake_running));
  const status = $derived(
    statusLine(assignment, { wakeDue: detail.wake_due, wakeRunning: wakeRunning }),
  );
  const dueText = $derived(wakeDueText(detail.wake_due));
  const maxCost = $derived(assignment.budget.max_cost_usd ?? 0);
  const maxWakes = $derived(assignment.budget.max_wakes ?? 0);
  const home = $derived(detail.home_room);

  let busy = $state(false);
  let abandonOpen = $state(false);
  let abandonReason = $state('');
  let finishing = $state<AssignmentItem | null>(null);
  let finishingOpen = $state(false);
  let missing = $state('');
  let missingError = $state('');
  let noteText = $state('');
  let noteError = $state('');
  let reports = $state<Record<number, string>>({});
  let reportErrors = $state<Record<number, string>>({});
  let topUpKind = $state<'usd' | 'wakes'>('usd');
  let topUpText = $state('');
  let topUpError = $state('');
  let stillPaused = $state<AssignmentTopUpResult['still_paused'] | null>(null);

  function statusOf(e: unknown): number | undefined {
    return (e as { status?: number }).status;
  }

  /** After any action: an action can close bell rows, so the badge reads again now
   *  rather than at its next poll (ISSUE-1302). */
  async function changed() {
    invalidateNotificationCounts();
    await onChanged();
  }

  /** Runs one action, then reads again whatever it answered, since a refusal usually means
   *  the state moved. `besideField` takes a 400, a verdict on what was typed. */
  async function act(work: () => Promise<unknown>, besideField?: (message: string) => void) {
    if (busy) return false;
    busy = true;
    let done = false;
    try {
      await work();
      done = true;
    } catch (e) {
      const message = (e as Error).message || 'That did not work.';
      if (e instanceof AuthError) identity.expireSession();
      // The read below finds it gone and says so as it leaves.
      else if (statusOf(e) === 404) {
        /* nothing to add */
      } else if (statusOf(e) === 400 && besideField) besideField(message);
      else notifyError(message);
    } finally {
      await changed();
      busy = false;
    }
    return done;
  }

  /** A dialog's action: a refusal stays in the dialog, and the page reads again either way. */
  async function inDialog(work: () => Promise<unknown>) {
    try {
      await work();
    } catch (e) {
      if (e instanceof AuthError) {
        identity.expireSession();
        return;
      }
      if (statusOf(e) !== 404) throw e;
    } finally {
      await changed();
    }
  }

  async function confirmAbandon() {
    await inDialog(() => abandonAssignment(assignment.id, abandonReason.trim()));
    abandonReason = '';
  }

  async function confirmFinishing() {
    const item = finishing;
    if (!item) return;
    await inDialog(() => confirmAssignmentItem(assignment.id, item.id));
  }

  function confirmItem(item: AssignmentItem) {
    // The one confirmation that can end the assignment says so first (ISSUE-1297).
    if (item.completes) {
      finishing = item;
      finishingOpen = true;
    } else act(() => confirmAssignmentItem(assignment.id, item.id));
  }

  async function sendBack() {
    missingError = '';
    const done = await act(
      () => sendBackAssignment(assignment.id, missing.trim()),
      (message) => (missingError = message),
    );
    if (done) missing = '';
  }

  async function markDone(actionId: number) {
    reportErrors[actionId] = '';
    const done = await act(
      () => completeAssignmentHandoff(assignment.id, actionId, (reports[actionId] ?? '').trim()),
      (message) => (reportErrors[actionId] = message),
    );
    if (done) delete reports[actionId];
  }

  async function sendNote() {
    noteError = '';
    const done = await act(
      () => noteAssignment(assignment.id, noteText.trim()),
      (message) => (noteError = message),
    );
    if (done) noteText = '';
  }

  async function topUp() {
    topUpError = '';
    stillPaused = null;
    const amount = parseNumber(topUpText, topUpKind === 'usd' ? 'float' : 'int');
    if (amount === null || amount <= 0) {
      topUpError = topUpKind === 'usd' ? 'Enter a number of dollars.' : 'Enter a number of wakes.';
      return;
    }
    const done = await act(
      async () => {
        const result = await topUpAssignment(
          assignment.id,
          topUpKind === 'usd' ? { usd: amount } : { wakes: amount },
        );
        stillPaused = result.still_paused ?? null;
      },
      (message) => (topUpError = message),
    );
    if (done) topUpText = '';
  }

  /** A room token is never empty, so the empty value can stand for no home room. */
  const NO_HOME = '';
  const homeOptions = $derived([
    { value: NO_HOME, label: 'None, the bell only' },
    ...detail.home_room_choices.map((choice) => ({ value: choice.token, label: choice.label })),
  ]);

  function setHome(value: string) {
    const current = home ? home.token : NO_HOME;
    if (value === current) return;
    act(() => setAssignmentHomeRoom(assignment.id, value === NO_HOME ? null : value));
  }

  function canConfirm(item: AssignmentItem): boolean {
    return can.live && item.kind === 'confirmed' && item.status !== 'confirmed';
  }

  function cadenceText(minutes: number): string {
    if (minutes % 1440 === 0)
      return minutes === 1440 ? 'Every day' : `Every ${minutes / 1440} days`;
    if (minutes % 60 === 0) return minutes === 60 ? 'Every hour' : `Every ${minutes / 60} hours`;
    return `Every ${minutes} minutes`;
  }
</script>

<PageHeader
  title={assignment.title}
  back={{ href: backHref, label: 'Assignments' }}
  description={status}
  align="start"
>
  {#snippet badge()}
    <Badge size="sm" variant={ASSIGNMENT_STATE_VARIANT[assignment.state]}
      >{ASSIGNMENT_STATE_LABEL[assignment.state]}</Badge
    >
  {/snippet}
  {#snippet actions()}
    <div class="hstack wrap">
      {#if assignment.state === 'draft'}
        <Button
          size="sm"
          variant="secondary"
          href="{base}{detail.chat_href}"
          reload={isServerActionPath(detail.chat_href)}>Open chat</Button
        >
      {/if}
      {#if can.reopen}
        <Button
          size="sm"
          variant="secondary"
          disabled={busy}
          onclick={() => act(() => reopenAssignment(assignment.id))}>Reopen</Button
        >
      {/if}
      {#if can.resume}
        <Button
          size="sm"
          variant="secondary"
          disabled={busy}
          onclick={() => act(() => resumeAssignment(assignment.id))}>Resume</Button
        >
      {/if}
      {#if can.wake}
        <Button
          size="sm"
          variant="secondary"
          disabled={busy}
          onclick={() => act(() => wakeAssignment(assignment.id))}>Wake now</Button
        >
      {/if}
      {#if can.pause}
        <Button
          size="sm"
          variant="secondary"
          disabled={busy}
          onclick={() => act(() => pauseAssignment(assignment.id))}>Pause</Button
        >
      {/if}
      {#if can.abandon}
        <Button size="sm" variant="danger" disabled={busy} onclick={() => (abandonOpen = true)}
          >Abandon</Button
        >
      {/if}
    </div>
  {/snippet}
</PageHeader>

{#if detail.completion_after_wake}
  <Alert variant="info" title="Completes when this wake ends">
    You confirmed the last item. The wake running now finishes first, then the checks run again, and
    if every one still passes the assignment is completed.
  </Alert>
{/if}

{#if proposesCompletion(assignment)}
  <Card
    title="It says it is done"
    description="Its wake believes every item is met. Complete it, or send it back with what is missing and it carries on."
  >
    {#if detail.completion_evidence}
      {@render prose(detail.completion_evidence)}
    {/if}
    <Field
      label="What is missing"
      description="Only needed to send it back. The next wake reads it as your words."
      error={missingError}
    >
      <TextArea bind:value={missing} rows={2} invalid={Boolean(missingError)} />
    </Field>
    {#snippet footer()}
      <Button size="sm" variant="secondary" disabled={busy || !missing.trim()} onclick={sendBack}
        >Send back</Button
      >
      <Button
        size="sm"
        variant="primary"
        disabled={busy}
        onclick={() => act(() => completeAssignment(assignment.id))}>Complete</Button
      >
    {/snippet}
  </Card>
{/if}

{#if detail.open_handoffs.length > 0}
  <Card
    title="Steps for you"
    description="A wake handed these to you. Report each one done here or in chat, and the next wake reads your report. Each also sits in your notifications until you do."
  >
    <ul class="divided-list">
      {#each detail.open_handoffs as handoff (handoff.id)}
        <li class="vstack handoff">
          {@render prose(handoff.text, 'step')}
          {#if handoff.report || handoff.due_at}
            <p class="caption wake-text">
              {#if handoff.report}Report back: {handoff.report}{/if}{#if handoff.report && handoff.due_at}{' · '}{/if}{#if handoff.due_at}Due
                <Timestamp value={handoff.due_at} />{/if}
            </p>
          {/if}
          {#if !finished}
            <Field label="Your report" error={reportErrors[handoff.id]}>
              <TextArea
                bind:value={() => reports[handoff.id] ?? '', (next) => (reports[handoff.id] = next)}
                rows={2}
                invalid={Boolean(reportErrors[handoff.id])}
              />
            </Field>
            <div class="row-actions">
              <Button
                size="sm"
                variant="secondary"
                disabled={busy || !(reports[handoff.id] ?? '').trim()}
                onclick={() => markDone(handoff.id)}>Mark done</Button
              >
            </div>
          {/if}
        </li>
      {/each}
    </ul>
  </Card>
{/if}

{#if detail.items.length > 0}
  <Card
    title="Done when"
    description="It is complete once every item is met. Checked items are tested against the files in its folder after each wake; the others are yours to confirm."
  >
    <ul class="divided-list">
      {#each detail.items as item (item.id)}
        {@const shown = itemStatus(item)}
        <li class="item-row">
          <div class="item-text">
            <p class="wake-text">{item.text}</p>
            <p class="caption wake-text">
              {item.kind === 'mechanical'
                ? 'Checked automatically'
                : 'You confirm this'}{#if item.detail}{' · '}{item.detail}{/if}
            </p>
          </div>
          <div class="hstack">
            <Badge size="sm" variant={shown.variant} uppercase={false}>{shown.label}</Badge>
            {#if canConfirm(item)}
              <Button
                size="sm"
                variant={item.completes ? 'primary' : 'secondary'}
                disabled={busy}
                ariaLabel={item.completes
                  ? `Confirm and finish: ${item.text}`
                  : `Confirm ${item.text}`}
                onclick={() => confirmItem(item)}
                >{item.completes ? 'Confirm and finish…' : 'Confirm'}</Button
              >
            {/if}
          </div>
        </li>
      {/each}
    </ul>
  </Card>
{/if}

<Card title="Schedule">
  <dl class="kv">
    {#if wakeRunning}
      <dt>Now</dt>
      <dd>A wake is running.</dd>
    {:else if dueText}
      <dt>Now</dt>
      <dd>{dueText}</dd>
    {/if}
    {#if assignment.next_wake_at && !finished}
      <dt>Next wake</dt>
      <dd><Timestamp value={assignment.next_wake_at} format="datetime" /></dd>
    {/if}
    {#if !finished}
      <dt>Checks in</dt>
      <dd>{cadenceText(assignment.cadence_minutes)}, or sooner when you leave a note</dd>
    {/if}
    {#if assignment.deadline}
      <dt>Deadline</dt>
      <dd><Timestamp value={assignment.deadline} format="datetime" /></dd>
    {/if}
    {#if assignment.closed_at}
      <dt>Closed</dt>
      <dd><Timestamp value={assignment.closed_at} format="datetime" /></dd>
    {/if}
  </dl>
</Card>

{#if !finished}
  <Card
    title="Notices"
    description="When it hands you a step, pauses, says it is done or reports progress, you get a notice in your notifications. It can also be posted to one of your own chats, where you can reply to it."
  >
    <Field label="Also post to" layout="inline">
      <!-- Keyed so a refused pick goes back to what the server holds. -->
      {#key detail}
        <Select
          ariaLabel="Post notices to"
          placeholder="Choose a room"
          value={home ? home.token : NO_HOME}
          options={homeOptions}
          disabled={busy}
          onValueChange={setHome}
        />
      {/key}
    </Field>
    {#if home && home.usable && home.href}
      <p class="caption">
        Posted to <a href="{base}{home.href}" data-sveltekit-reload>{home.label}</a> as well as your notifications.
      </p>
    {:else if home}
      <Alert appearance="inline" variant="warn">
        {home.label} can no longer take notices, so they go to your notifications only. Pick another chat,
        or None.
      </Alert>
    {/if}
  </Card>
{/if}

<Card
  title="Budget"
  description="Counted in list-price dollars, the charter's own unit, so this is a budget and not what you were billed."
  footer={can.live ? topUpFooter : undefined}
>
  <div class="vstack budget-meters">
    <div class="vstack budget-line">
      <p class="num">{usd(ledger.cost_usd)} of {usd(maxCost)} list price</p>
      <Meter value={ledger.cost_usd} max={maxCost || 1} label="Cost used" />
    </div>
    <div class="vstack budget-line">
      <p class="num">{ledger.wakes} of {maxWakes} wakes</p>
      <Meter value={ledger.wakes} max={maxWakes || 1} label="Wakes used" />
    </div>
  </div>
  {#if ledger.unmeasured_wakes > 0}
    <p class="caption">
      {ledger.unmeasured_wakes === 1
        ? '1 wake could not be measured and counts'
        : `${ledger.unmeasured_wakes} wakes could not be measured and count`} as nothing here. The wake
      limit still applies.
    </p>
  {/if}
  {#if can.live}
    <ul class="list-reset divided-list top-up">
      <li>
        <Field label="Top up" layout="inline">
          <ToggleGroup
            label="Top up"
            options={[
              { value: 'usd', label: 'Dollars' },
              { value: 'wakes', label: 'Wakes' },
            ]}
            bind:value={topUpKind}
            onValueChange={() => (topUpError = '')}
          />
        </Field>
      </li>
      <li>
        <Field
          label={topUpKind === 'usd' ? 'Dollars to add' : 'Wakes to add'}
          layout="inline"
          error={topUpError}
        >
          <Input
            bind:value={topUpText}
            inputmode={topUpKind === 'usd' ? 'decimal' : 'numeric'}
            autocomplete="off"
            invalid={Boolean(topUpError)}
            onkeydown={(e: KeyboardEvent) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                void topUp();
              }
            }}
          />
        </Field>
      </li>
    </ul>
    {#if stillPaused}
      <Alert appearance="inline" variant="warn" role="status">
        It is still paused. That leaves {usd(stillPaused.remaining.cost_usd)} and
        {stillPaused.remaining.wakes} wakes{#if stillPaused.cheapest_wake_usd !== null}, and its
          cheapest wake so far cost {usd(stillPaused.cheapest_wake_usd)}{/if}.
      </Alert>
    {/if}
  {/if}
</Card>

{#snippet prose(text: string, extra = '')}
  <div class="markdown wake-prose {extra}">{@html renderUntrustedMarkdown(text)}</div>
{/snippet}

{#snippet topUpFooter()}
  <Button size="sm" variant="secondary" disabled={busy || !topUpText.trim()} onclick={topUp}
    >Top up</Button
  >
{/snippet}

{#if can.live}
  <Card
    title="Note"
    description="The next wake reads it as your words, and it makes the next wake come sooner."
  >
    <Field label="Your note" error={noteError}>
      <TextArea bind:value={noteText} rows={3} invalid={Boolean(noteError)} />
    </Field>
    {#snippet footer()}
      <Button size="sm" variant="secondary" disabled={busy || !noteText.trim()} onclick={sendNote}
        >Send</Button
      >
    {/snippet}
  </Card>
{/if}

<Card title="Charter" description="Set in chat. To change it, ask there.">
  {#snippet actions()}
    <div class="hstack">
      <Button
        size="sm"
        variant="secondary"
        href="{base}{detail.chat_href}"
        reload={isServerActionPath(detail.chat_href)}>Open chat</Button
      >
      <Button
        size="sm"
        variant="secondary"
        href="{base}{detail.folder_href}"
        reload={isServerActionPath(detail.folder_href)}>Open folder</Button
      >
    </div>
  {/snippet}
  <h3>Goal</h3>
  {@render prose(detail.goal)}
  <h3>What it may do without asking</h3>
  {@render prose(detail.autonomy)}
  {#if detail.frozen.length > 0}
    <h3>Frozen commitments</h3>
    <dl class="kv">
      {#each detail.frozen as commitment (commitment.id)}
        <dt class="wake-text">{commitment.name}</dt>
        <dd class="wake-text">{commitment.value}</dd>
      {/each}
    </dl>
  {/if}
</Card>

{#if detail.wakes.length > 0}
  <Card title="Recent wakes" description={detail.notice}>
    <ul class="divided-list">
      {#each detail.wakes as wake, index (wake.seq)}
        <li class="vstack wake">
          <div class="hstack wrap wake-head">
            <span class="title-card num">Wake {wake.seq}</span>
            {#if wake.started_at}
              <Timestamp class="caption" value={wake.started_at} format="datetime" />
            {/if}
          </div>
          <p class="caption">
            {firedByText(wake.fired_by)}. {outcomeText(wake.outcome)}. {wake.cost_usd === null
              ? 'Cost not measured'
              : `${usd(wake.cost_usd)} list price`}.
          </p>
          {#if wake.summary}
            <Disclosure summary="Summary" open={index === 0}>
              {@render prose(wake.summary)}
              {#if wake.summary_truncated}
                <p class="caption">Cut short here.</p>
              {/if}
            </Disclosure>
          {/if}
        </li>
      {/each}
    </ul>
  </Card>
{/if}

{#if detail.network}
  <NetworkAccessCard
    title="Network access"
    subject={detail.network}
    showJobText={false}
    externalSkills={detail.external_skills}
    onChanged={changed}
  />
  <CredentialAccessCard
    subject={detail.network}
    offered={detail.credentials ?? null}
    onChanged={changed}
  />
{/if}

<ConfirmDialog
  bind:open={abandonOpen}
  title="Abandon this assignment"
  confirmLabel="Abandon"
  busyLabel="Abandoning…"
  confirmVariant="danger"
  onConfirm={confirmAbandon}
>
  {#snippet body()}
    <div class="vstack">
      <p>This stops {assignment.title} for good. Its folder and its record stay.</p>
      <Field label="Reason" optional>
        <TextArea bind:value={abandonReason} rows={2} />
      </Field>
    </div>
  {/snippet}
</ConfirmDialog>

<ConfirmDialog
  bind:open={finishingOpen}
  title="Finish this assignment"
  confirmLabel="Confirm and finish"
  busyLabel="Confirming…"
  confirmVariant="primary"
  onConfirm={confirmFinishing}
>
  {#snippet body()}
    <div class="vstack">
      <p>
        This is the last item for you to confirm. Confirming it completes {assignment.title} if every
        check passes: it stops waking and asks nothing more of you. You can reopen it later.
      </p>
      {#if wakeRunning && assignment.state !== 'paused'}
        <p>
          A wake is running now. Your confirmation is saved at once, and the assignment completes
          when that wake ends, if every check still passes then. If the wake fails or breaks a
          check, it stays open and the next wake reads your confirmation.
        </p>
      {/if}
      <p class="caption">
        To answer a step it handed you, use Mark done under Steps for you instead.
      </p>
    </div>
  {/snippet}
</ConfirmDialog>

<style>
  .wake-text {
    margin: 0;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  .wake-prose {
    overflow-wrap: anywhere;
  }
  .wake-prose :global(.md-link-dest) {
    color: var(--text-muted);
  }
  .step {
    font-weight: var(--weight-medium);
  }
  .handoff,
  .wake {
    --vstack-gap: var(--space-2);
  }
  .budget-line {
    --vstack-gap: var(--space-1);
  }
  .row-actions {
    display: flex;
    justify-content: flex-end;
  }
  .item-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }
  .item-text {
    flex: 1 1 12rem;
    min-width: 0;
  }
  .wake-head {
    justify-content: space-between;
  }
  .top-up {
    margin-top: var(--space-3);
  }
</style>
