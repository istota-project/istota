<script lang="ts">
  import { Button } from '@minot/ui';
  import UserAvatar from '$lib/components/UserAvatar.svelte';

  const TEXT_SURFACE_LABELS: Record<string, string> = { sms: 'SMS', whatsapp: 'WhatsApp' };

  let {
    onConfirm,
    onReject,
    busy = false,
    botName = 'Istota',
    botAvatar = null,
    answeredByText = null,
    approvalAction = null,
  }: {
    onConfirm: () => void;
    onReject: () => void;
    busy?: boolean;
    // Who is asking. The card is raised inside a turn whose header names the
    // bot, but a confirmation lands on a continuation row as often as not and
    // that row has no header — so the identity is the card's own.
    botName?: string;
    // The bot icon's content hash off `/me`. `null` is "no icon set", which
    // renders the chip and issues no request; the default is what keeps a
    // caller that knows nothing about avatars rendering what it did before.
    botAvatar?: string | null;
    // The surface whose text answers this question ('sms' | 'whatsapp'), per
    // task from the server: a sentence in place of the buttons. Null when the
    // buttons answer it, whatever room the card is in.
    answeredByText?: string | null;
    // The one action the park declared (#1345). Model-written, so it is a
    // text node and is introduced as what was asked for, not as a summary.
    approvalAction?: string | null;
  } = $props();

  const replyLabel = $derived(
    answeredByText ? (TEXT_SURFACE_LABELS[answeredByText] ?? answeredByText) : null,
  );
</script>

<div class="confirm-card">
  <span class="hstack">
    <!-- The wrapper the size is set on, never the card: `--avatar-size`
		     inherits, so putting it on `.confirm-card` would resize anything
		     nested under it later. -->
    <span class="confirm-actor">
      <UserAvatar kind="bot" version={botAvatar} label={botName} />
    </span>
    <span class="confirm-label">
      {#if approvalAction}
        Approval asked for: <span class="confirm-action">{approvalAction}</span>
      {:else}
        This action needs your confirmation.
      {/if}
    </span>
  </span>
  {#if replyLabel}
    <span class="confirm-elsewhere muted">Reply by {replyLabel} to answer.</span>
  {:else}
    <div class="confirm-actions">
      <Button variant="primary" size="sm" disabled={busy} onclick={onConfirm}>Confirm</Button>
      <Button variant="secondary" size="sm" disabled={busy} onclick={onReject}>Cancel</Button>
    </div>
  {/if}
</div>

<style>
  .confirm-card {
    margin-top: var(--space-2);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-3);
    flex-wrap: wrap;
    background: var(--surface-base);
    border: 1px solid var(--border-default);
    border-radius: var(--radius-card);
    padding: var(--space-2) var(--space-3);
  }
  /* Actor and sentence travel together, so the card's own `space-between`
	   pushes the buttons to the far edge and not the face away from the words. */
  .confirm-actor {
    /* Proportionate to the one line of --text-sm beside it, and set here
		   because Avatar deliberately owns no size of its own. */
    --avatar-size: 1.25rem;
    display: flex;
    flex: 0 0 auto;
  }
  .confirm-label {
    font-size: var(--text-sm);
    color: var(--text-secondary);
    min-width: 0;
  }
  .confirm-action {
    color: var(--text-primary);
    overflow-wrap: anywhere;
  }
  .confirm-elsewhere {
    font-size: var(--text-sm);
  }
  .confirm-actions {
    display: flex;
    gap: var(--space-2);
  }
</style>
