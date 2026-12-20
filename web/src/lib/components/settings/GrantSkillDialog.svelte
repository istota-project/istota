<script lang="ts">
  import { addNetworkGrant } from '$lib/api';
  import { ConfirmDialog } from '@minot/ui';
  import type { Confirm } from '@minot/ui/ui/confirm.svelte';

  let {
    request,
    subject,
    onChanged,
    onGranted,
  }: {
    /** Asked with the skill's name; the dialog is open while it holds one. */
    request: Confirm<string>;
    subject: string;
    onChanged: () => void | Promise<void>;
    /** The grant landed, called before the refresh. */
    onGranted?: (skill: string) => void;
  } = $props();

  async function confirmSkill() {
    const skill = request.target;
    if (!skill) return;
    await addNetworkGrant(subject, `skill:${skill}`);
    onGranted?.(skill);
    await onChanged();
  }
</script>

<ConfirmDialog
  bind:open={request.open}
  title="Grant {request.target ?? 'this skill'}"
  message="This grant is unbounded. With {request.target ??
    'this skill'}, it can send what it holds to any host a page or a command names, and no host list applies."
  confirmLabel="Grant"
  busyLabel="Granting…"
  confirmVariant="danger"
  onConfirm={confirmSkill}
/>
