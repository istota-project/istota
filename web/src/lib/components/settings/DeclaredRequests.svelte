<script lang="ts">
  import {
    addNetworkGrant,
    AuthError,
    decideNetworkDeclared,
    dismissNetworkRefusal,
    type NetworkSubject,
  } from '$lib/api';
  import {
    ACCESS_REQUESTS,
    UNBOUNDED_SKILLS,
    credentialOf,
    entryLabel,
    orderEntries,
    skillOf,
  } from '$lib/settings/jobState';
  import { getCurrentUser } from '$lib/userContext';
  import { Button, ConfirmDialog } from '@minot/ui';
  import { notifyError } from '@minot/ui/stores/notices';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import GrantSkillDialog from './GrantSkillDialog.svelte';
  import JobAccessDialog from './JobAccessDialog.svelte';
  import JobText from './JobText.svelte';
  import RequestEntry from './RequestEntry.svelte';

  let {
    subject,
    heading = 'Declared by this job',
    caption = 'Its entry in CRON.md asks for these, and it runs without them until you decide. Approve what you expect it to need.',
    textWithheld = false,
    settingsHref,
    busy = $bindable(false),
    onChanged,
    onDecided,
  }: {
    subject: NetworkSubject;
    heading?: string;
    caption?: string;
    /** `subject.job` came without its text, so nothing that shows the text for approval is
     *  offered: no Approve all, and a reach is approved in Settings. */
    textWithheld?: boolean;
    /** Where the job is decided in full, for a reach while `textWithheld`. */
    settingsHref?: string;
    /** Bound by a caller whose own buttons should wait while a decision is out. */
    busy?: boolean;
    onChanged: () => void | Promise<void>;
    /** A decision landed, before the refresh: what it was and which entries. */
    onDecided?: (decision: Decision, entries: string[]) => void;
  } = $props();

  type Decision = 'approved' | 'denied';

  const identity = getCurrentUser();

  const job = $derived(subject.job);
  // What the job's CRON.md asks for is apart from what a run was refused, where a page
  // may have chosen the name: only the first can be approved all at once. A row from an
  // older backend has no origin and reads as refused. Mail and a stored credential each
  // have an approval of their own.
  const declared = $derived(
    subject.refused.filter(
      (row) =>
        row.origin === 'declared' && row.entry !== 'mail' && credentialOf(row.entry) === null,
    ),
  );
  const shown = $derived(orderEntries(declared, (row) => row.entry));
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

  async function run(work: () => Promise<unknown>, decided?: [Decision, string[]]) {
    if (busy) return;
    busy = true;
    try {
      await work();
      if (decided) onDecided?.(...decided);
      await onChanged();
    } catch (e) {
      failed(e);
      // The set or the job may have moved under the button: show what holds now.
      try {
        await onChanged();
      } catch (refresh) {
        failed(refresh);
      }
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
    void run(() => addNetworkGrant(subject.subject, entry), ['approved', [entry]]);
  }

  async function confirmApproveAll() {
    const entries = declared.map((row) => row.entry);
    try {
      await decideNetworkDeclared(subject.subject, 'approve', entries, job?.digest ?? '');
      onDecided?.('approved', entries);
    } catch (e) {
      // The set or the text may have moved. Show what the job asks for now.
      await onChanged();
      throw e;
    }
    await onChanged();
  }

  function denyAll() {
    const entries = declared.map((row) => row.entry);
    void run(
      () => decideNetworkDeclared(subject.subject, 'deny', entries, ''),
      ['denied', entries],
    );
  }
</script>

{#if declared.length > 0}
  <div class="section-head">
    <h3>{heading}</h3>
    {#if declared.length > 1}
      <span class="hstack">
        {#if !textWithheld}
          <Button size="sm" disabled={busy} onclick={() => approveAll.ask(true)}>Approve all</Button
          >
        {/if}
        <Button size="sm" variant="secondary" disabled={busy} onclick={denyAll}>Deny all</Button>
      </span>
    {/if}
  </div>
  <p class="caption">{caption}</p>
  {#if textWithheld}
    <p class="caption">
      The job's text did not fit here, so approving everything at once, or its access, is done in
      Settings.
    </p>
  {/if}
  <ul class="divided-list">
    {#each shown as row (row.entry)}
      <li class="entry-row">
        <RequestEntry entry={row.entry} />
        <span class="hstack">
          {#if textWithheld && ACCESS_REQUESTS.has(row.entry)}
            {#if settingsHref}
              <Button
                size="sm"
                variant="secondary"
                href={settingsHref}
                ariaLabel="Approve {entryLabel(row.entry)} in Settings">Open in Settings</Button
              >
            {/if}
          {:else}
            <Button
              size="sm"
              variant="secondary"
              disabled={busy}
              ariaLabel="Approve {entryLabel(row.entry)}"
              onclick={() => approveDeclared(row.entry)}>Approve</Button
            >
          {/if}
          <Button
            size="sm"
            variant="secondary"
            disabled={busy}
            ariaLabel="Deny {entryLabel(row.entry)}"
            onclick={() =>
              run(() => dismissNetworkRefusal(subject.subject, row.entry), ['denied', [row.entry]])}
            >Deny</Button
          >
        </span>
      </li>
    {/each}
  </ul>
{/if}

<GrantSkillDialog
  request={grantSkill}
  subject={subject.subject}
  {onChanged}
  onGranted={(skill) => onDecided?.('approved', [`skill:${skill}`])}
/>

<JobAccessDialog
  request={approveAccess}
  subject={subject.subject}
  {job}
  {onChanged}
  onGranted={(access) => onDecided?.('approved', [access])}
/>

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
      <ul class="approve-list list-reset">
        {#each shown as row (row.entry)}
          <li><RequestEntry entry={row.entry} /></li>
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
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }

  .entry-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }
</style>
