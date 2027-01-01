<script lang="ts">
  /**
   * One notification, opened.
   *
   * The full body, the `status_note` where there is one, and **every** action —
   * the row above shows at most two.
   *
   * Close is always there and does nothing but close. Dismiss is there too
   * unless the server withholds it: where the row's own buttons close it either
   * way (Approve and Decline, Send and Discard), since the two pairs would look
   * alike and are not, and while a held mail is being sent (#1379).
   *
   * **The body is markdown, for every source, and drawn here alone**, through
   * `renderNotice`: raw HTML is shown as text, an image is a link, and a labelled
   * link names where it goes, since a body can quote a stranger. The status note
   * goes the same way, for the commands it names. The title is a
   * text node. A question of the bot's own comes as `approval` instead, drawn by
   * the chat card's `ApprovalText`.
   */
  import { base } from '$app/paths';
  import {
    isSafeActionPath,
    isServerActionPath,
    type NotificationAction,
    type ResolvedNotification,
  } from '$lib/api';
  import { Alert, Button, Modal } from '@minot/ui';
  import ApprovalText from '$lib/components/chat/ApprovalText.svelte';
  import { renderNotice } from '$lib/markdown';
  import { canDismiss } from './dismissAll';

  interface Props {
    item: ResolvedNotification | null;
    open: boolean;
    onOpenChange: (open: boolean) => void;
    onAction: (item: ResolvedNotification, action: NotificationAction) => void;
    onDismiss: (item: ResolvedNotification) => void;
  }

  let { item, open, onOpenChange, onAction, onDismiss }: Props = $props();

  const variants: Record<string, 'primary' | 'secondary' | 'danger'> = {
    primary: 'primary',
    default: 'secondary',
    danger: 'danger',
  };

  /** Only the actions that can actually be issued.
   *
   * The modal renders every action the row has, unlike the row itself which
   * takes the first two — so this drops nothing a user could have used. An
   * action whose path fails the allowlist is not offered rather than rendered
   * as a button that refuses when pressed. */
  const actions = $derived(
    (item?.actions ?? []).filter(
      (a) =>
        (a.method === 'POST' && isSafeActionPath(a.endpoint)) ||
        (a.method === 'LINK' && isSafeActionPath(a.href)),
    ),
  );
</script>

{#if item}
  <Modal {open} {onOpenChange} title={item.title} width="30rem">
    {#if item.from_account}
      <p class="detail-from caption">From {item.from_account.label}</p>
    {/if}
    {#if item.approval}
      <div class="detail-approval">
        <ApprovalText text={item.approval.question} action={item.approval.action} />
      </div>
    {:else if item.body}
      <div class="detail-body markdown">{@html renderNotice(item.body)}</div>
    {/if}
    {#if item.status_note}
      <!-- Says *why* there are no actions. An empty action list on its own
           conflates "this draft is mid-send" with "nobody registered this
           source", which are different things to tell someone. -->
      <div class="detail-note">
        <Alert appearance="inline" variant="info">
          <div class="markdown">{@html renderNotice(item.status_note)}</div>
        </Alert>
      </div>
    {/if}
    {#if isSafeActionPath(item.link)}
      <!-- Checked, not merely truthy-tested. `link` and `href` are the *worse*
           pair of the three URL fields: they land in an anchor, where a
           text-node rule buys nothing and a `javascript:` or off-origin
           absolute URL would sail straight through. The server validates every
           view it emits, but the browser is the side that follows the link, so
           it checks too. A path that fails is simply not offered. -->
      <p class="detail-link"><a href="{base}{item.link}">Open</a></p>
    {/if}
    {#snippet footer()}
      <Button variant="secondary" size="sm" onclick={() => onOpenChange(false)}>Close</Button>
      {#if canDismiss(item)}
        <Button
          variant="secondary"
          size="sm"
          title="Clear this from your notifications. It comes back if it happens again."
          onclick={() => onDismiss(item!)}>Dismiss</Button
        >
      {/if}
      {#each actions as action (action.id)}
        {#if action.method === 'LINK' && action.href}
          <Button
            variant={variants[action.kind] ?? 'secondary'}
            size="sm"
            reload={isServerActionPath(action.href)}
            href="{base}{action.href}">{action.label}</Button
          >
        {:else if action.method === 'POST'}
          <Button
            variant={variants[action.kind] ?? 'secondary'}
            size="sm"
            onclick={() => onAction(item!, action)}>{action.label}</Button
          >
        {/if}
      {/each}
    {/snippet}
  </Modal>
{/if}

<style>
  .detail-from {
    margin: 0 0 var(--space-2);
    overflow-wrap: anywhere;
  }

  /* As `ApprovalText` sets its text, so one row reads like the next. */
  .detail-body {
    overflow-wrap: anywhere;
    color: var(--text-primary);
    font-size: var(--text-base);
    line-height: var(--leading-normal);
  }

  /* A list's own item margins would add to the space around the text. */
  .detail-body > :global(:first-child > li:first-child) {
    margin-top: 0;
  }

  .detail-body > :global(:last-child > li:last-child) {
    margin-bottom: 0;
  }

  .detail-approval {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }

  .detail-note {
    margin: var(--space-3) 0 0;
  }

  .detail-link {
    margin: var(--space-3) 0 0;
    font-size: var(--text-sm);
  }
</style>
