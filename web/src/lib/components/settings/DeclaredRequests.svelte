<script lang="ts">
  import {
    addNetworkGrant,
    AuthError,
    decideNetworkDeclared,
    dismissNetworkRefusal,
    type NetworkSubject,
  } from '$lib/api';
  import { ACCESS_REQUESTS, UNBOUNDED_SKILLS, entryLabel, skillOf } from '$lib/settings/jobState';
  import { getCurrentUser } from '$lib/userContext';
  import { Button, ConfirmDialog } from '@minot/ui';
  import { notifyError } from '@minot/ui/stores/notices';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import GrantSkillDialog from './GrantSkillDialog.svelte';
  import JobAccessDialog from './JobAccessDialog.svelte';
  import JobText from './JobText.svelte';

  let {
    subject,
    heading = 'Declared by this job',
    busy = $bindable(false),
    onChanged,
  }: {
    subject: NetworkSubject;
    heading?: string;
    /** Bound by a caller whose own buttons should wait while a decision is out. */
    busy?: boolean;
    onChanged: () => void | Promise<void>;
  } = $props();

  const identity = getCurrentUser();

  const job = $derived(subject.job);
  // What the job's CRON.md asks for is apart from what a run was refused, where a page
  // may have chosen the name: only the first can be approved all at once. A row from an
  // older backend has no origin and reads as refused.
  const declared = $derived(
    subject.refused.filter((row) => row.origin === 'declared' && row.entry !== 'mail'),
  );
  const declaredAccess = $derived(declared.find((row) => ACCESS_REQUESTS.has(row.entry)) ?? null);
  const declaredUnbounded = $derived(
    declared
      .map((row) => skillOf(row.entry))
      .filter((name): name is string => name !== null && UNBOUNDED_SKILLS.has(name)),
  );

  const grantSkill = createConfirm<string>();
  const approveAccess = createConfirm<'public' | 'open'>();
  const approveAll = createConfirm<true>();

  function failed(e: unknown) {
    if (e instanceof AuthError) identity.expireSession();
    else notifyError((e as Error).message || 'That could not be saved.');
  }

  async function run(work: () => Promise<unknown>) {
    if (busy) return;
    busy = true;
    try {
      await work();
      await onChanged();
    } catch (e) {
      failed(e);
    } finally {
      busy = false;
    }
  }

  function approveDeclared(entry: string) {
    if (ACCESS_REQUESTS.has(entry)) {
      if (job) approveAccess.ask(entry as 'public' | 'open');
      return;
    }
    const skill = skillOf(entry);
    if (skill !== null && UNBOUNDED_SKILLS.has(skill)) {
      grantSkill.ask(skill);
      return;
    }
    void run(() => addNetworkGrant(subject.subject, entry));
  }

  async function confirmApproveAll() {
    const entries = declared.map((row) => row.entry);
    try {
      await decideNetworkDeclared(subject.subject, 'approve', entries, job?.digest ?? '');
    } catch (e) {
      // The set or the text may have moved. Show what the job asks for now.
      await onChanged();
      throw e;
    }
    await onChanged();
  }

  function denyAll() {
    const entries = declared.map((row) => row.entry);
    void run(() => decideNetworkDeclared(subject.subject, 'deny', entries, ''));
  }
</script>

{#if declared.length > 0}
  <div class="section-head">
    <h3>{heading}</h3>
    {#if declared.length > 1}
      <span class="hstack">
        <Button size="sm" disabled={busy} onclick={() => approveAll.ask(true)}>Approve all</Button>
        <Button size="sm" variant="secondary" disabled={busy} onclick={denyAll}>Deny all</Button>
      </span>
    {/if}
  </div>
  <p class="caption">
    Its entry in CRON.md asks for these, and it runs without them until you decide. Approve what you
    expect it to need.
  </p>
  <ul class="divided-list">
    {#each declared as row (row.entry)}
      <li class="entry-row">
        <span class="entry-name" class:mono={!ACCESS_REQUESTS.has(row.entry)}
          >{entryLabel(row.entry)}</span
        >
        <span class="hstack">
          <Button
            size="sm"
            variant="secondary"
            disabled={busy}
            ariaLabel="Approve {entryLabel(row.entry)}"
            onclick={() => approveDeclared(row.entry)}>Approve</Button
          >
          <Button
            size="sm"
            variant="secondary"
            disabled={busy}
            ariaLabel="Deny {entryLabel(row.entry)}"
            onclick={() => run(() => dismissNetworkRefusal(subject.subject, row.entry))}
            >Deny</Button
          >
        </span>
      </li>
    {/each}
  </ul>
{/if}

<GrantSkillDialog request={grantSkill} subject={subject.subject} {onChanged} />

<JobAccessDialog request={approveAccess} subject={subject.subject} {job} {onChanged} />

<ConfirmDialog
  bind:open={approveAll.open}
  title="Approve everything this job declared"
  confirmLabel="Approve all"
  busyLabel="Saving…"
  confirmVariant={declaredAccess || declaredUnbounded.length > 0 ? 'danger' : 'primary'}
  onConfirm={confirmApproveAll}
>
  {#snippet body()}
    <div class="vstack">
      <p>This job may then use each of these:</p>
      <ul class="approve-list">
        {#each declared as row (row.entry)}
          <li class:mono={!ACCESS_REQUESTS.has(row.entry)}>{entryLabel(row.entry)}</li>
        {/each}
      </ul>
      {#if declaredUnbounded.length > 0}
        <p>
          With {declaredUnbounded.join(' and ')}, it can send what it holds to any host a page or a
          command names, and no host list applies.
        </p>
      {/if}
      {#if declaredAccess?.entry === 'public'}
        <p>
          With public access it runs with open web and nothing private: no memory, no files, no
          credentials and no room notes.
        </p>
      {:else if declaredAccess}
        <p>
          Full access is unbounded. This text runs with your browser profile and every skill, and
          can send what it reads to any public host.
        </p>
      {/if}
      {#if declaredAccess}
        <p>You are approving this exact text. Editing it drops the approval.</p>
        {#if job}<JobText {job} />{/if}
      {/if}
    </div>
  {/snippet}
</ConfirmDialog>

<style>
  .section-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .approve-list {
    margin: 0;
    overflow-wrap: anywhere;
  }

  .entry-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .entry-name {
    min-width: 0;
    overflow-wrap: anywhere;
  }
</style>
