<script lang="ts">
  /**
   * One notification, opened.
   *
   * The full body, the `status_note` where there is one, and **every** action —
   * the row above shows at most two.
   *
   * Close is always there and does nothing but close. Dismiss appears on a row
   * with no actions, which is the case it exists for: a row whose source is no
   * longer registered is one nobody can explain, and the user still has to be
   * able to clear it. On a row that has actions, answering *is* how it closes,
   * and offering Dismiss beside Approve and Decline asks the reader to tell
   * apart two pairs of buttons that look alike and are not. The exception is a
   * row the server marks `dismissible`: its actions are links, none of which
   * answers it, so without Dismiss nothing here would clear it (ISSUE-1297).
   * The server says `false` for a held mail that is being sent: the row has no
   * actions, and clearing it would lose the question if the send fails (#1379).
   *
   * **No `{@html}` here.** `title` and `body` carry
   * a stranger's subject line and a bot-composed question built from it, so both
   * are text nodes. The body additionally sets `white-space: pre-wrap`, which
   * renders its line breaks without turning any of it into markup. A question of
   * the bot's own comes as `approval` instead, drawn by the chat card's `ApprovalText`.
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

  /** The body cut into runs of `> ` lines and everything else, both still text. */
  const bodyParts = $derived.by(() => {
    const parts: { quote: boolean; lines: string[] }[] = [];
    for (const line of (item?.body ?? '').split('\n')) {
      const quote = /^>( |$)/.test(line);
      const last = parts[parts.length - 1];
      if (last?.quote === quote) last.lines.push(line);
      else parts.push({ quote, lines: [line] });
    }
    return parts
      .map(({ quote, lines }) => ({
        quote,
        text: (quote ? lines.map((line) => line.slice(2)) : lines)
          .join('\n')
          .replace(/^\n+|\n+$/g, ''),
      }))
      .filter((part) => part.text);
  });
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
      <div class="detail-body">
        {#each bodyParts as part, i (i)}
          {#if part.quote}<blockquote>{part.text}</blockquote>{:else}<p>{part.text}</p>{/if}
        {/each}
      </div>
    {/if}
    {#if item.status_note}
      <!-- Says *why* there are no actions. An empty action list on its own
           conflates "this draft is mid-send" with "nobody registered this
           source", which are different things to tell someone. -->
      <div class="detail-note">
        <Alert appearance="inline" variant="info">{item.status_note}</Alert>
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
      <!-- Close always; Dismiss only when there is nothing else to do.
           Four buttons reading Close / Dismiss / Approve / Decline asks the
           user to distinguish two pairs that do not differ in any way they can
           see. The rule instead: **the item's own actions are what close it.**
           Answering the question is what ends a held email; Close just closes
           the window and leaves the row alone.

           Dismiss survives for the one case it was written for -- a row with no
           actions at all, including one whose source is no longer registered.
           A notification nobody can explain is still one the user has to be able
           to clear, and there is nothing else on that modal that would. A
           `dismissible` row is the same case: its actions only open pages. -->
      <Button variant="secondary" size="sm" onclick={() => onOpenChange(false)}>Close</Button>
      {#if item.dismissible ?? actions.length === 0}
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

  .detail-body {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    /* The stored text is what a producer wrote; its line breaks are part of it.
       pre-wrap renders them without any of it becoming markup. */
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    color: var(--text-secondary);
    font-size: var(--text-sm);
    line-height: var(--leading-normal);
  }

  .detail-body p,
  .detail-body blockquote {
    margin: 0;
  }

  .detail-body blockquote {
    padding-left: var(--space-3);
    border-left: 2px solid var(--border-default);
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
