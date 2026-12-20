<script lang="ts">
  import { setNetworkJobAccess, type NetworkJob } from '$lib/api';
  import { ConfirmDialog } from '@minot/ui';
  import type { Confirm } from '@minot/ui/ui/confirm.svelte';
  import JobText from './JobText.svelte';

  let {
    request,
    subject,
    job,
    onChanged,
    onGranted,
  }: {
    /** Asked with the access to give; the dialog is open while it holds one. */
    request: Confirm<'public' | 'open'>;
    subject: string;
    job: NetworkJob | null;
    onChanged: () => void | Promise<void>;
    /** The access was set, called before the refresh. */
    onGranted?: (access: 'public' | 'open') => void;
  } = $props();

  const needsApproval = $derived(
    Boolean(request.target && job && job.needs_approval[request.target]),
  );

  async function confirmAccess() {
    const kind = request.target;
    if (!kind || !job) return;
    try {
      await setNetworkJobAccess(subject, kind, job.digest);
    } catch (e) {
      // The text may have moved. Show what it says now under the refusal.
      await onChanged();
      throw e;
    }
    onGranted?.(kind);
    await onChanged();
  }
</script>

<ConfirmDialog
  bind:open={request.open}
  title={request.target === 'public' ? 'Give this job public access' : 'Give this job full access'}
  confirmLabel={needsApproval ? 'Approve' : 'Change access'}
  busyLabel="Saving…"
  confirmVariant="danger"
  onConfirm={confirmAccess}
>
  {#snippet body()}
    <div class="vstack">
      {#if request.target === 'public'}
        <p>
          This text runs with open web and nothing private: no memory, no files, no credentials and
          no room notes. A job that relies on any of those will stop working.
        </p>
      {:else}
        <p>
          Full access is unbounded. This text runs with your browser profile and every skill, and
          can send what it reads to any public host.
        </p>
      {/if}
      {#if needsApproval}
        <p>You are approving this exact text. Editing it drops the approval.</p>
      {:else}
        <p>Your operator lets this run without approval, so its text is not reviewed.</p>
      {/if}
      {#if job}<JobText {job} />{/if}
    </div>
  {/snippet}
</ConfirmDialog>
