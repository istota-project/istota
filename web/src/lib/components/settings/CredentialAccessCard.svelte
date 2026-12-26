<script lang="ts">
  /**
   * The stored credentials one assignment, or one job without a room, may use (#1391).
   * Each is approved by name, here only: Approve all, the chat card and the one-use
   * link never include one. A job's approval is for the text its owner read.
   */
  import {
    approveNetworkCredential,
    AuthError,
    dismissNetworkRefusal,
    removeNetworkGrant,
    type NetworkSubject,
    type OfferedCredential,
  } from '$lib/api';
  import { credentialOf } from '$lib/settings/jobState';
  import { getCurrentUser } from '$lib/userContext';
  import { Alert, Button, Card, ConfirmDialog, Disclosure, Timestamp } from '@minot/ui';
  import { notifyError } from '@minot/ui/stores/notices';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import JobText from './JobText.svelte';
  import JobTextChanges from './JobTextChanges.svelte';

  let {
    subject,
    offered,
    onChanged,
  }: {
    subject: NetworkSubject;
    /** The owner's stored credentials. Null where no approval is checked: no card then. */
    offered: OfferedCredential[] | null;
    onChanged: () => void | Promise<void>;
  } = $props();

  const identity = getCurrentUser();

  const job = $derived(subject.job);
  const what = $derived(job ? 'job' : 'assignment');
  const approved = $derived(subject.credentials ?? []);
  const requests = $derived(
    subject.refused.flatMap((row) => {
      const name = credentialOf(row.entry);
      return name === null ? [] : [{ ...row, name }];
    }),
  );
  const addable = $derived(
    (offered ?? []).filter(
      ({ name }) => !approved.includes(name) && !requests.some((row) => row.name === name),
    ),
  );
  const hostsOf = (name: string) =>
    offered?.find((item) => item.name === name)?.hosts.join(', ') ?? '';

  /** One the run can only read: it is stored without a site. */
  const readOnly = (name: string | null) =>
    offered?.some((item) => item.name === name && item.hosts.length === 0) ?? false;

  const overHttp = (name: string | null) => name !== null && hostsOf(name).includes('http://');

  let busy = $state(false);
  const approve = createConfirm<string>();
  const asked = $derived(requests.find((row) => row.name === approve.target) ?? null);

  async function run(work: () => Promise<unknown>) {
    if (busy) return;
    busy = true;
    try {
      await work();
      await onChanged();
    } catch (e) {
      if (e instanceof AuthError) identity.expireSession();
      else notifyError((e as Error).message || 'That could not be saved.');
    } finally {
      busy = false;
    }
  }

  async function confirmApprove() {
    const name = approve.target;
    if (!name) return;
    try {
      await approveNetworkCredential(subject.subject, name, job?.digest ?? '');
    } catch (e) {
      // The text may have moved, or the credential gone. Show what holds now.
      await onChanged();
      throw e;
    }
    await onChanged();
  }
</script>

{#snippet credential(name: string)}
  <span class="credential">
    <span class="name mono">{name}</span>
    {#if hostsOf(name)}
      <span class="caption">{hostsOf(name)}</span>
    {:else if readOnly(name)}
      <span class="caption">No site, only read</span>
    {/if}
  </span>
{/snippet}

{#if offered !== null}
  <Card title="Credentials">
    {#if subject.credentials_unavailable}
      <p class="caption">{subject.credentials_unavailable}</p>
    {:else}
      <p class="caption">
        This {what} uses only the stored credentials you approve here, whatever access you gave your rooms.
        A credential works on its own sites, and those also have to be listed under Network access.
      </p>

      {#if requests.length > 0}
        <h3>Requested</h3>
        <ul class="list-reset divided-list">
          {#each requests as row (row.entry)}
            {@const known = offered.some((item) => item.name === row.name)}
            <li class="vstack request">
              <div class="entry-row">
                {@render credential(row.name)}
                <span class="hstack">
                  {#if known}
                    <Button
                      size="sm"
                      variant="secondary"
                      disabled={busy}
                      ariaLabel="Approve {row.name}"
                      onclick={() => approve.ask(row.name)}>Approve</Button
                    >
                  {/if}
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={busy}
                    ariaLabel="Dismiss {row.name}"
                    onclick={() => run(() => dismissNetworkRefusal(subject.subject, row.entry))}
                    >Dismiss</Button
                  >
                </span>
              </div>
              {#if !known}
                <p class="caption">You have no stored credential with this name.</p>
              {/if}
              {#if row.dropped_approval}
                <p class="caption">
                  You approved it on
                  <Timestamp value={row.dropped_approval.approved_at} format="datetime" />. The
                  job's text changed on
                  <Timestamp value={row.dropped_approval.text_changed_at} format="datetime" />, so
                  it needs approving again.
                </p>
              {/if}
            </li>
          {/each}
        </ul>
      {/if}

      {#if approved.length > 0}
        <h3>Approved</h3>
        <ul class="list-reset divided-list">
          {#each approved as name (name)}
            <li class="entry-row">
              {@render credential(name)}
              <Button
                size="sm"
                variant="secondary"
                disabled={busy}
                ariaLabel="Remove {name}"
                onclick={() => run(() => removeNetworkGrant(subject.subject, `credential:${name}`))}
                >Remove</Button
              >
            </li>
          {/each}
        </ul>
      {/if}

      {#if addable.length > 0}
        <Disclosure summary="Add a credential">
          <div class="hstack wrap">
            {#each addable as { name } (name)}
              <Button
                size="sm"
                variant="secondary"
                disabled={busy}
                ariaLabel="Add {name}"
                onclick={() => approve.ask(name)}>{name}</Button
              >
            {/each}
          </div>
        </Disclosure>
      {:else if offered.length === 0}
        <p class="caption">You have no stored credentials. Add one in Settings, Credentials.</p>
      {/if}
    {/if}
  </Card>
{/if}

<ConfirmDialog
  bind:open={approve.open}
  title="Let this {what} use {approve.target ?? 'this credential'}"
  confirmLabel="Approve"
  busyLabel="Saving…"
  confirmVariant="danger"
  onConfirm={confirmApprove}
>
  {#snippet body()}
    <div class="vstack">
      <p>
        {#if readOnly(approve.target)}
          It reads {approve.target} itself, without asking you, from its next run. The credential has
          no site, so the secret is not limited to one.
        {:else}
          It signs in with {approve.target} on its own, without asking you, from its next run.
          {#if approve.target && hostsOf(approve.target)}
            The credential is only sent to {hostsOf(approve.target)}.
          {/if}
        {/if}
      </p>
      {#if overHttp(approve.target)}
        <p>
          One of its sites is not encrypted. That site also needs Allow HTTP in the credential's own
          access, in Settings, Credentials.
        </p>
      {/if}
      {#if job}
        <p>You are approving this exact text. Editing it drops the approval.</p>
        {#if asked?.dropped_approval}
          {#if asked.dropped_approval.changes === null}
            <Alert appearance="inline" variant="info">
              The change since you approved it is too long to compare here.
            </Alert>
          {:else}
            <JobTextChanges changes={asked.dropped_approval.changes} />
          {/if}
        {/if}
        <JobText {job} />
      {:else}
        <p>This ends when the assignment is completed or abandoned.</p>
      {/if}
    </div>
  {/snippet}
</ConfirmDialog>

<style>
  .entry-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .request {
    --vstack-gap: var(--space-1);
  }

  .credential {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 0 var(--space-2);
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .name {
    font-size: var(--text-sm);
  }
</style>
