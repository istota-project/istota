<script lang="ts">
  /**
   * What an approval asks for: the request, and the action the park declared.
   *
   * The one place it is drawn, for the card in the transcript and for the
   * notification under the bell, so the two cannot show different things.
   */
  import type { MentionTarget } from '$lib/mentions';
  import { renderMarkdown } from '$lib/markdown';

  let {
    text = '',
    action = null,
    mentions,
  }: {
    text?: string;
    // The one action the park declared (#1345). Model-written, so it is a
    // text node and is introduced as what was asked for, not as a summary.
    action?: string | null;
    mentions?: readonly MentionTarget[];
  } = $props();
</script>

{#if text.trim()}
  <div class="body markdown">
    {@html renderMarkdown(text, mentions)}
  </div>
{/if}
{#if action}
  <p class="confirm-label">
    Approval asked for: <span class="confirm-action">{action}</span>
  </p>
{/if}

<style>
  .body {
    font-size: var(--text-base);
    line-height: var(--leading-normal);
    color: var(--text-primary);
    word-break: break-word;
    max-width: var(--chat-body-max);
  }
  .confirm-label {
    margin: 0;
    font-size: var(--text-sm);
    color: var(--text-secondary);
  }
  .confirm-action {
    color: var(--text-primary);
    overflow-wrap: anywhere;
  }
</style>
