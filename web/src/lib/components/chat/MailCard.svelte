<script lang="ts">
  import { Mail, Paperclip } from '@lucide/svelte';
  import { base } from '$app/paths';
  import { chatFileUrl } from '$lib/api';
  import { copyText } from '@minot/ui/clipboard';
  import { Badge, Icon, KebabMenu, type BadgeVariant, type KebabItem } from '@minot/ui';
  import { renderUntrustedMarkdown } from '$lib/markdown';
  import {
    addressLabel,
    formatMailDate,
    formatSize,
    MAIL_STATE_LABELS,
    SENDER_CHECKS,
    senderCheck,
    senderMarks,
    type MailCardData,
  } from './mailCard';
  import type { MailAddress, MailDiscuss } from '$lib/api';

  /** Addresses a list shows before it folds the rest into "+N more". */
  const SHOWN_ADDRESSES = 3;

  const STATE_VARIANTS: Record<Exclude<MailCardData['state'], 'sent' | undefined>, BadgeVariant> = {
    held: 'warn',
    failed: 'danger',
    discarded: 'neutral',
    unconfirmed: 'warn',
  };

  let {
    card,
    collapsed = false,
    onDiscuss,
  }: {
    card: MailCardData;
    // The one-line form used under a private note; it expands to the card.
    collapsed?: boolean;
    // Opens the private room with the composer linked to the thread, for a
    // card with no note to land on (section 0c).
    onDiscuss?: (discuss: MailDiscuss) => void;
  } = $props();

  // Seeded from the prop once: the reader's expand is theirs from then on.
  // svelte-ignore state_referenced_locally
  let folded = $state(collapsed);
  let quotedShown = $state(false);
  let headersShown = $state(false);
  let expandedLists = $state<Record<string, boolean>>({});

  const incoming = $derived(card.direction === 'in');
  const directionLabel = $derived(incoming ? 'Received by email' : 'Sent by email');
  const check = $derived(senderCheck(card));
  const marks = $derived(senderMarks(card));
  // "Sent by email" already says a sent mail went out; any other state means it
  // did not, so its badge takes the label's place rather than sitting beside it.
  const unsent = $derived(card.state && card.state !== 'sent' ? card.state : null);
  const date = $derived(formatMailDate(card.date));
  const counterpart = $derived.by(() => {
    if (incoming) return card.from ? `From ${addressLabel(card.from, card.labels)}` : '';
    const first = card.to[0] ?? card.cc[0];
    return first ? `To ${addressLabel(first, card.labels)}` : '';
  });
  const copyAddress = $derived(incoming ? card.from?.address : (card.to[0] ?? card.cc[0])?.address);
  // Headers are the stored metadata, so a card with none offers none.
  const hasHeaders = $derived(incoming && !card.fallback);
  // A received body is read as markdown, so an HTML mail's converted links and
  // quotes render. A sent one renders only when its text was converted from the
  // HTML part it went out with (#831); otherwise it stays as typed, as mailed.
  const rendered = $derived(incoming || !!card.markdown);
  const bodyHtml = $derived(rendered ? renderUntrustedMarkdown(card.body) : '');
  const restHtml = $derived(incoming ? renderUntrustedMarkdown(card.rest) : '');

  const menu = $derived.by(() => {
    const items: KebabItem[] = [];
    if (copyAddress) {
      const address = copyAddress;
      items.push({
        label: 'Copy address',
        onSelect: () => void copyText(address, { label: 'Address copied' }),
      });
    }
    if (card.discuss && onDiscuss) {
      const discuss = card.discuss;
      items.push({
        label: 'Discuss in private chat',
        onSelect: () => onDiscuss(discuss),
      });
    } else if (card.notePath) {
      items.push({
        label: 'Discuss in private chat',
        href: `${base}${card.notePath}`,
        reload: true,
      });
    }
    if (hasHeaders) {
      items.push({
        label: headersShown ? 'Hide headers' : 'Show headers',
        onSelect: () => (headersShown = !headersShown),
      });
    }
    return items;
  });

  const checkLabel: Record<string, string> = {
    verified: 'Verified',
    failed: 'Failed',
    none: 'Not checked',
  };
</script>

{#snippet people(label: string, list: MailAddress[])}
  {#if list.length}
    {@const open = !!expandedLists[label]}
    {@const shown = open ? list : list.slice(0, SHOWN_ADDRESSES)}
    <div class="mail-field">
      <span class="mail-field-label">{label}:</span>{' '}<span class="mail-field-value"
        >{#each shown as person, i (i)}<span class="mail-person" title={person.address}
            >{addressLabel(person, card.labels)}</span
          >{i < shown.length - 1 ? ', ' : ''}{/each}
        {#if !open && list.length > SHOWN_ADDRESSES}
          {' '}<button
            class="mail-link link-action"
            type="button"
            onclick={() => (expandedLists = { ...expandedLists, [label]: true })}
            >+{list.length - SHOWN_ADDRESSES} more</button
          >
        {/if}</span
      >
    </div>
  {/if}
{/snippet}

{#snippet direction()}
  {#if unsent}
    <Badge class="mail-state" variant={STATE_VARIANTS[unsent]} size="sm"
      >{MAIL_STATE_LABELS[unsent]}</Badge
    >
  {:else}
    <span>{directionLabel}</span>
  {/if}
{/snippet}

<div class="mail-card" data-testid="mail-card" data-direction={card.direction}>
  {#if folded}
    <button
      class="mail-collapsed"
      data-testid="mail-collapsed"
      type="button"
      aria-expanded="false"
      onclick={() => (folded = false)}
    >
      <span class="mail-mark" aria-hidden="true"><Icon icon={Mail} size="sm" /></span>
      {@render direction()}
      {#if counterpart}<span class="mail-counterpart-inline">· {counterpart}</span>{/if}
      {#if card.subject}<span class="mail-subject-inline">· {card.subject}</span>{/if}
    </button>
  {:else}
    <div class="mail-head">
      <div class="mail-head-meta">
        <span class="mail-mark" aria-hidden="true"><Icon icon={Mail} size="sm" /></span>
        {@render direction()}
        {#if date}<span class="mail-date">{date}</span>{/if}
      </div>
      <span class="mail-menu">
        <KebabMenu items={menu} ariaLabel="Mail actions" />
      </span>
    </div>
    {#if card.subject || (incoming && card.from) || card.to.length || card.cc.length}
      <div class="mail-fields">
        {#if card.subject}
          <div class="mail-field">
            <span class="mail-field-label">Subject:</span>{' '}<span
              class="mail-field-value mail-subject">{card.subject}</span
            >
          </div>
        {/if}
        {#if incoming && card.from}
          <div class="mail-field" data-testid="mail-from">
            <span class="mail-field-label">From:</span>{' '}<span class="mail-field-value"
              ><span class="mail-person">{addressLabel(card.from, card.labels)}</span>
              {#if addressLabel(card.from, card.labels) !== card.from.address}
                <span class="mail-address">&lt;{card.from.address}&gt;</span>
              {/if}
              {#each marks as mark (mark)}
                {@const { label, icon: CheckGlyph, warn } = SENDER_CHECKS[mark]}
                <span
                  class="mail-check"
                  class:mail-check-warn={warn}
                  role="img"
                  title={label}
                  aria-label={label}
                  data-testid="sender-check"
                  data-check={mark}><Icon icon={CheckGlyph} size="sm" /></span
                >
              {/each}</span
            >
          </div>
        {/if}
        {@render people('To', card.to)}
        {@render people('Cc', card.cc)}
      </div>
    {/if}
    {#if card.state === 'held' && card.notePath}
      <div class="mail-badges">
        <a class="mail-link link-action" href="{base}{card.notePath}" data-sveltekit-reload
          >Open in your private chat</a
        >
      </div>
    {/if}
    {#if card.body}
      {#if rendered}
        <div class="mail-body markdown">{@html bodyHtml}</div>
      {:else}
        <div class="mail-body mail-plain">{card.body}</div>
      {/if}
    {/if}
    {#if card.rest}
      <button
        class="mail-link link-action mail-quoted-toggle"
        type="button"
        aria-expanded={quotedShown}
        onclick={() => (quotedShown = !quotedShown)}
        >{quotedShown ? 'Hide quoted text' : 'Show quoted text'}</button
      >
      {#if quotedShown}
        <div class="mail-body markdown mail-quoted">{@html restHtml}</div>
      {/if}
    {/if}
    {#if card.attachments.length}
      <div class="mail-attachments">
        {#each card.attachments as item, i (i)}
          {@const size = formatSize(item.size)}
          {#if item.path}
            <a class="mail-attachment" href={chatFileUrl(item.path)} download={item.filename}
              ><Icon icon={Paperclip} size="xs" />
              {item.filename}{#if size}<span class="mail-size">{size}</span>{/if}</a
            >
          {:else}
            <span class="mail-attachment"
              ><Icon icon={Paperclip} size="xs" />
              {item.filename}{#if size}<span class="mail-size">{size}</span>{/if}</span
            >
          {/if}
        {/each}
      </div>
    {/if}
    {#if hasHeaders && headersShown}
      <dl class="mail-headers" data-testid="mail-headers">
        <dt>Message-ID</dt>
        <dd>{card.messageId || '—'}</dd>
        <dt>In-Reply-To</dt>
        <dd>{card.inReplyTo || '—'}</dd>
        <dt>Date</dt>
        <dd>{card.date || '—'}</dd>
        <dt>Sender check</dt>
        <dd>
          {checkLabel[card.senderCheck ?? 'none']}{check ? ` (${SENDER_CHECKS[check].label})` : ''}
        </dd>
        <dt>Trusted</dt>
        <dd>{card.trusted ? 'Yes' : 'No'}</dd>
      </dl>
    {/if}
  {/if}
</div>

<style>
  /* The external-turn surface (`Message.svelte`'s `.external`), set as its own
     block so the card reads the same in a thread room, the private email
     room and under a note. */
  .mail-card {
    width: 100%;
    max-width: var(--chat-body-max);
    padding: var(--space-2);
    background: var(--surface-reading-card);
    border-left: 2px solid var(--border-hover);
    border-radius: var(--radius-sm);
  }
  /* Centred rather than baseline: the icon and the badge have no text
     baseline worth matching, and on baseline the envelope sat below the line. */
  .mail-head-meta,
  .mail-collapsed {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: var(--space-2);
    font-size: var(--text-xs);
    color: var(--text-dim);
  }
  /* The metadata wraps under itself; the menu stays on the first line. */
  .mail-head {
    display: flex;
    align-items: flex-start;
    gap: var(--space-2);
  }
  .mail-head-meta {
    flex: 1 1 auto;
    min-width: 0;
  }
  .mail-collapsed {
    flex-wrap: nowrap;
    width: 100%;
    padding: 0;
    background: none;
    border: none;
    font: inherit;
    font-size: var(--text-xs);
    text-align: left;
    cursor: pointer;
  }
  .mail-mark {
    display: inline-flex;
    color: var(--text-muted);
  }
  .mail-menu {
    flex: none;
  }
  /* The one-line form stays one line: the label or state keeps its width, and
     the counterpart and the subject (attacker-supplied, routinely long) clip. */
  .mail-collapsed > :global(*) {
    flex: none;
    white-space: nowrap;
  }
  .mail-collapsed > .mail-counterpart-inline,
  .mail-collapsed > .mail-subject-inline {
    flex: 0 1 auto;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .mail-collapsed > .mail-subject-inline {
    flex-grow: 1;
    color: var(--text-secondary);
  }
  .mail-fields {
    margin-top: var(--space-2);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-sm);
    overflow: hidden;
  }
  .mail-field {
    display: flex;
    gap: var(--space-2);
    padding: var(--space-1) var(--space-2);
    font-size: var(--text-xs);
    color: var(--text-secondary);
  }
  .mail-field:nth-child(odd) {
    background: var(--surface-stripe);
  }
  .mail-field-label {
    flex: 0 0 4.5em;
    color: var(--text-muted);
  }
  .mail-field-value {
    flex: 1 1 auto;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .mail-subject {
    font-weight: var(--weight-semibold);
    color: var(--text-primary);
  }
  .mail-address {
    color: var(--text-muted);
  }
  .mail-badges {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--space-2);
    margin-top: var(--space-1);
  }
  .mail-check-warn {
    color: var(--status-danger-fg);
  }
  .mail-check {
    display: inline-flex;
    vertical-align: -2px;
    margin-left: var(--space-1);
    color: var(--text-muted);
  }
  .mail-link {
    font-size: var(--text-xs);
  }
  /* Menlo, then the faces it is drawn from or close to on other systems:
     DejaVu Sans Mono (Linux), Consolas (Windows). */
  .mail-body {
    margin-top: var(--space-2);
    font-family: Menlo, 'DejaVu Sans Mono', 'Bitstream Vera Sans Mono', Consolas, monospace;
    font-size: var(--text-sm);
    line-height: var(--leading-normal);
    color: var(--text-primary);
    overflow-wrap: anywhere;
  }
  .mail-plain {
    white-space: pre-wrap;
  }
  .mail-quoted,
  .mail-quoted :global(blockquote) {
    color: var(--text-muted);
  }
  .mail-body :global(.md-link-dest) {
    color: var(--text-muted);
  }
  .mail-quoted-toggle {
    display: block;
    margin-top: var(--space-1);
  }
  .mail-attachments {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
    margin-top: var(--space-2);
  }
  .mail-attachment {
    font-size: var(--text-xs);
    color: var(--text-secondary);
  }
  .mail-attachment :global(.ui-icon) {
    vertical-align: text-bottom;
  }
  a.mail-attachment {
    color: var(--link);
  }
  .mail-size {
    margin-left: var(--space-1);
    color: var(--text-muted);
  }
  .mail-headers {
    display: grid;
    grid-template-columns: max-content 1fr;
    gap: var(--space-1) var(--space-2);
    margin: var(--space-2) 0 0;
    font-size: var(--text-xs);
    color: var(--text-secondary);
  }
  .mail-headers dt {
    color: var(--text-muted);
  }
  .mail-headers dd {
    margin: 0;
    overflow-wrap: anywhere;
  }
</style>
