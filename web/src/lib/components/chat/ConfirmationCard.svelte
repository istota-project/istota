<script lang="ts">
  /**
   * One question a turn parked on, from asked to answered.
   *
   * The card is the transcript's record of the question, so answering it changes
   * what its last line says and nothing else: the buttons give way to the choice
   * and its time, at the same height, and the card stays where it was asked.
   */
  import type { Component, Snippet } from 'svelte';
  import { Ban, Check, Clock, CornerDownRight, ShieldQuestionMark, X } from '@lucide/svelte';
  import type { ApprovalOutcome } from '$lib/api';
  import { Button, Icon, Timestamp } from '@minot/ui';

  const TEXT_SURFACE_LABELS: Record<string, string> = { sms: 'SMS', whatsapp: 'WhatsApp' };

  const OUTCOMES: Record<ApprovalOutcome, { icon: Component; label: string; note?: string }> = {
    approved: { icon: Check, label: 'Approved' },
    declined: { icon: X, label: 'Declined' },
    expired: { icon: Clock, label: 'Expired', note: 'Nobody answered in time.' },
    superseded: {
      icon: CornerDownRight,
      label: 'Not answered',
      note: 'A newer message took its place.',
    },
    closed: { icon: Ban, label: 'Not approved' },
  };

  let {
    onConfirm,
    onReject,
    open = true,
    busy = false,
    answeredByText = null,
    approvalAction = null,
    outcome = null,
    answeredAt = null,
    children,
  }: {
    onConfirm?: () => void;
    onReject?: () => void;
    // Whether this reader can answer it here. A question that is neither open
    // nor answered is somebody else's, still waiting.
    open?: boolean;
    busy?: boolean;
    // The surface whose text answers this question ('sms' | 'whatsapp'), per
    // task from the server: a sentence in place of the buttons. Null when the
    // buttons answer it, whatever room the card is in.
    answeredByText?: string | null;
    // The one action the park declared (#1345). Model-written, so it is a
    // text node and is introduced as what was asked for, not as a summary.
    approvalAction?: string | null;
    outcome?: ApprovalOutcome | null;
    answeredAt?: string | null;
    // The question itself, where nothing above the card already shows it.
    children?: Snippet;
  } = $props();

  const settled = $derived(outcome ? OUTCOMES[outcome] : null);
  const replyLabel = $derived(
    answeredByText ? (TEXT_SURFACE_LABELS[answeredByText] ?? answeredByText) : null,
  );
</script>

<article
  class="confirm-card {outcome ?? 'waiting'}"
  class:bare={!children && !approvalAction}
  aria-label="Approval request"
>
  <span class="micro-label"><Icon icon={ShieldQuestionMark} size="xs" /> Approval request</span>
  {@render children?.()}
  {#if approvalAction}
    <p class="confirm-label">
      Approval asked for: <span class="confirm-action">{approvalAction}</span>
    </p>
  {/if}
  <div class="confirm-foot" role="status">
    {#if settled}
      <span class="confirm-outcome">
        <Icon icon={settled.icon} size="sm" />
        {settled.label}
      </span>
      <Timestamp class="caption num" value={answeredAt} format="time" />
      {#if settled.note}
        <span class="caption">{settled.note}</span>
      {/if}
    {:else if !open}
      <span class="caption">Waiting for an answer.</span>
    {:else if replyLabel}
      <span class="caption">Reply by {replyLabel} to answer.</span>
    {:else}
      <Button variant="primary" size="sm" disabled={busy} onclick={onConfirm}>Approve</Button>
      <Button variant="secondary" size="sm" disabled={busy} onclick={onReject}>Decline</Button>
    {/if}
  </div>
</article>

<style>
  .confirm-card {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    background: var(--surface-base);
    border: 1px solid var(--border-default);
    /* The "waiting on you" edge `DraftCard` carries; an answer recolours it. */
    border-left: 3px solid var(--status-warn-fg);
    border-radius: var(--radius-card);
    /* Uniform, as the other filled blocks of a turn's content column are. */
    padding: var(--space-2);
    font-size: var(--text-sm);
  }
  .confirm-card.approved {
    border-left-color: var(--status-success-fg);
  }
  .confirm-card.declined {
    border-left-color: var(--status-danger-fg);
  }
  .confirm-card.expired,
  .confirm-card.superseded,
  .confirm-card.closed {
    border-left-color: var(--text-muted);
  }
  .confirm-card :global(.micro-label) {
    display: inline-flex;
    align-items: center;
    gap: 0.3em;
  }
  .confirm-label {
    margin: 0;
    color: var(--text-secondary);
  }
  .confirm-action {
    color: var(--text-primary);
    overflow-wrap: anywhere;
  }
  .confirm-foot {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2);
    /* The buttons' height, so an answer moves nothing below the card. */
    min-height: var(--control-height-sm);
    box-sizing: content-box;
    padding-top: var(--space-2);
    border-top: 1px solid var(--border-subtle);
  }
  /* The two answers are opposites side by side, so a thumb gets the field
     height and a wider gap. */
  @media (pointer: coarse), (max-width: 768px) {
    .confirm-foot {
      --control-height-sm: var(--control-height-lg);
      column-gap: var(--space-3);
    }
  }
  /* With the question above the card there is nothing to divide: one line. */
  .bare {
    flex-flow: row wrap;
    align-items: center;
    justify-content: space-between;
  }
  .bare .confirm-foot {
    padding-top: 0;
    border-top: 0;
  }
  .confirm-outcome {
    display: inline-flex;
    align-items: center;
    gap: var(--space-1);
    font-weight: var(--weight-semibold);
    color: var(--text-secondary);
  }
  .approved .confirm-outcome {
    color: var(--status-success-fg);
  }
  .declined .confirm-outcome {
    color: var(--status-danger-fg);
  }
</style>
