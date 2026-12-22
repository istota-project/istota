<script lang="ts">
  /**
   * One outbound email the approval gate is holding, and the surface it is
   * answered from.
   *
   * Larger than `ConfirmationCard` on purpose: what is being approved is a
   * specific set of bytes going to a specific set of addresses, so the card
   * renders the drafted body and the whole recipient list rather than a
   * summary. The single promise this feature makes is that approving sends
   * exactly what was read, which is a promise about *transformation*, not about
   * how much is on screen at once: the body is a text node under `pre-wrap` and
   * is never re-rendered, and `Send` and `Edit` both operate on the full stored
   * `body` — never on `shownBody`. Collapsing a long body behind an expander is
   * therefore a reading affordance and not an abbreviation of what is sent.
   *
   * `placement` is which of the two slots the card is in, and it sets how much
   * body shows before the expander. `turn` is inline under the assistant row
   * that composed the mail, where the reader arrived by scrolling to it and the
   * body is the thing they came for. `banner` is the page's own list above the
   * transcript, which is pinned chrome carrying drafts whose turn is not on
   * screen — there the card is competing with the transcript for the top of the
   * pane, so it previews a line or two and expands on request. `page` is the
   * signed-out review page a held-mail link opens (`routes/(public)/secret`):
   * the card is the page, so it has no head row (the page's heading and hold
   * reason say it), the body is never collapsed, and Send and Discard are
   * full-size buttons that stack on a phone. That page passes no `onEdit`,
   * and a card without one offers no Edit.
   *
   * An HTML draft that arrives with its readable `text` (the review page's
   * does; the chat's carries none) shows that text first, rendered as the mail
   * card renders a converted text part (`renderUntrustedMarkdown`: no image
   * drawn, a labelled link names its host), then every address the HTML loads
   * or links to, each with its kind, then the source behind a disclosure: the
   * text drops an image or a link with no text, which is where a beacon
   * planted in a stranger's mail would sit.
   *
   * Three shapes, checked in this order, because the later ones assume content
   * the earlier ones do not have:
   *
   * 1. `unreadable` — a stored column does not parse. Discard is the only
   *    action offered; approving is refused server-side anyway, and editing a
   *    body whose recipients we cannot read is worse than not offering it. One
   *    that is also `sending` gets the next shape's words and Dismiss.
   * 2. `status === 'sending'` — the row was claimed. While `send_in_progress`
   *    the mail is going out and the card offers nothing. Otherwise the sending
   *    process died before it reported back: nobody can know whether the mail
   *    went out, so the card says to check the Sent folder and offers Dismiss,
   *    which closes the row and sends nothing (#1379).
   * 3. `truncated` — the stream frame spent its byte budget; the full row comes
   *    from `GET /chat/drafts`, which the card asks for on mount.
   *
   * **Everything here is a text node**, but for that readable text, which goes
   * through the untrusted-mail renderer. The subject and body are
   * model-composed from a thread with a stranger, and the recipients are
   * addresses off that thread. Rendering any of it as markup is the injection
   * this whole feature exists to make harder, not easier.
   *
   * `t` is the review page's translator (`$lib/i18n/strings`), for the card's
   * own labels and buttons; the draft's fields are never translated. Chat
   * passes none, so its card reads the English literals beside each id.
   */
  import { Icon, Button, Disclosure, Badge } from '@minot/ui';
  import { Mail } from '@lucide/svelte';
  import type { OutboundDraft, DraftUrl } from '$lib/api';
  import { renderUntrustedMarkdown } from '$lib/markdown';
  import { holdReasonLabel } from './holdReason';
  import { english, type T } from '$lib/i18n/strings';

  let {
    draft,
    onApprove,
    onDiscard,
    onDismiss,
    onEdit,
    onNeedsFullRow,
    placement = 'turn',
    t = english,
  }: {
    draft: OutboundDraft;
    onApprove: (id: number) => Promise<boolean> | boolean;
    onDiscard: (id: number) => Promise<boolean> | boolean;
    /** Close a row whose send was interrupted. Absent: no Dismiss button. */
    onDismiss?: (id: number) => Promise<boolean> | boolean;
    /** Absent: no Edit button. */
    onEdit?: (id: number, body: string) => Promise<boolean> | boolean;
    /** A stub arrived on the stream; ask for the full set. */
    onNeedsFullRow?: () => void;
    /** Which slot this card is in. See the module comment. */
    placement?: 'turn' | 'banner' | 'page';
    /** The page's words for the card's labels. Absent: English. */
    t?: T;
  } = $props();

  let busy = $state(false);
  let editing = $state(false);
  let editBody = $state('');
  let expanded = $state(false);

  const unreadable = $derived(draft.unreadable === true);
  const sending = $derived(draft.status === 'sending');
  const interrupted = $derived(sending && draft.send_in_progress !== true);
  const truncated = $derived(draft.truncated === true);
  const body = $derived(draft.body ?? '');
  const recipients = $derived([...(draft.to ?? []), ...(draft.cc ?? []), ...(draft.bcc ?? [])]);
  const actions = $derived(draft.actions_taken ?? []);
  const page = $derived(placement === 'page');
  const buttonSize = $derived(page ? 'md' : 'sm');
  // The HTML draft's reading aids. The source stays what Send and Edit use.
  const readable = $derived(draft.html === true && typeof draft.text === 'string');
  // What the mail client fetches on opening first, since that is what can
  // report the opening to the sender.
  const KIND_ORDER: Record<DraftUrl['kind'], number> = { loaded: 0, form: 1, link: 2 };
  const KIND_LABEL: Record<DraftUrl['kind'], string> = $derived({
    loaded: t('page.draft_card.kind_loaded', 'Loaded when opened'),
    form: t('page.draft_card.kind_form', 'Form sends to'),
    link: t('page.draft_card.kind_link', 'Link'),
  });
  const urls = $derived(
    [...(draft.urls ?? [])].sort((a, b) => KIND_ORDER[a.kind] - KIND_ORDER[b.kind]),
  );
  const loadsSomething = $derived(urls.some((entry) => entry.kind === 'loaded'));
  const textHtml = $derived(readable ? renderUntrustedMarkdown(draft.text ?? '') : '');
  const reading = $derived(body);
  // Long bodies collapse to a readable preview with expand-in-place. The cut is
  // on the rendered text, never on what gets sent — `onEdit` posts `editBody`,
  // which is seeded from the full `body`.
  const PREVIEW_CHARS = 700;
  const longBody = $derived(!page && !readable && reading.length > PREVIEW_CHARS);
  // The ellipsis is folded in here rather than written beside the interpolation
  // in the markup: the block is `white-space: pre-wrap`, so a second expression
  // beside it lets the formatter break the line and turn its indentation into
  // rendered leading whitespace on the message being approved.
  // `slice` cuts on UTF-16 code units, so a cut landing between the halves of a
  // surrogate pair leaves a lone high surrogate and renders U+FFFD. On a card
  // whose whole claim is that what you read is what is sent, a replacement
  // character reads as the message itself being damaged.
  const preview = $derived(
    /[\uD800-\uDBFF]$/.test(reading.slice(0, PREVIEW_CHARS))
      ? reading.slice(0, PREVIEW_CHARS - 1)
      : reading.slice(0, PREVIEW_CHARS),
  );
  const shownBody = $derived(expanded || !longBody ? reading : `${preview}…`);

  // ---- The banner's compact form ------------------------------------------
  // Shortening the preview was not enough on its own: a body carrying a blank
  // line still renders as two paragraphs under `pre-wrap`, and the fields grid,
  // the actions list and the button row are each a row of their own — so two
  // held drafts still took most of the pane. Compact is a different *shape*,
  // not a shorter one: a head line, recipients and subject on one line, one
  // clipped line of body, and the buttons. Four rows, and it expands to the
  // full card in place.
  //
  // Editing is excluded because the textarea is the full-height surface the
  // whole card exists to offer; there is no compact way to write a reply.
  const compact = $derived(placement === 'banner' && !expanded && !editing);
  // Whitespace is collapsed rather than preserved, because this line is a
  // *label* for the held message and not the message itself — the paragraph
  // breaks are exactly what made 180 characters occupy three rows. Clipping is
  // CSS (`text-overflow: ellipsis`), so the line fits whatever width the card
  // has instead of guessing a character count that is wrong at one of them.
  // The full text is one click away and is what `Send` and `Edit` operate on.
  const peek = $derived(body.replace(/\s+/g, ' ').trim());
  // A draft held from a connected mail account names it; the bot box's do not.
  const summaryLine = $derived(
    [
      ...(draft.from_line ? [`From ${draft.from_line}`] : []),
      recipients.join(', ') || '(none)',
      draft.subject || '(no subject)',
    ].join(' · '),
  );

  // A stub carries no body, so the card cannot render what is being approved.
  // Asking on arrival is what turns it back into a full row.
  //
  // The latch is cleared the moment the row *stops* being truncated, rather
  // than being a once-per-instance flag. The stream frame is diffed against the
  // server's own baseline, which the client's refetch does not touch, so the
  // same draft is stubbed again on the next frame that changes anything — with
  // a permanent latch the card then sat on "Loading the held message…" forever,
  // offering no action on mail that was waiting to be answered.
  let asked = $state(false);
  $effect(() => {
    if (!truncated) {
      asked = false;
      return;
    }
    if (!asked) {
      asked = true;
      onNeedsFullRow?.();
    }
  });

  const reasonLabel = $derived(holdReasonLabel(draft.hold_reason, t));
  const noSubject = $derived(t('page.draft_card.no_subject', '(no subject)'));

  async function run(fn: () => Promise<boolean> | boolean) {
    if (busy) return;
    busy = true;
    try {
      await fn();
    } finally {
      busy = false;
    }
  }

  function startEdit() {
    editBody = body;
    editing = true;
  }

  async function saveEdit() {
    const next = editBody;
    await run(async () => {
      const ok = onEdit ? await onEdit(draft.id, next) : false;
      if (ok) editing = false;
      return ok;
    });
  }
</script>

{#snippet sendingState()}
  {#if interrupted}
    <p class="draft-note">
      This message was approved and the send did not report back, so it may already have gone out.
      Check your Sent folder before resending it. Dismiss closes this card and sends nothing.
    </p>
    {#if onDismiss}
      <div class="draft-actions">
        <Button
          variant="secondary"
          size="sm"
          disabled={busy}
          onclick={() => run(() => onDismiss(draft.id))}>Dismiss</Button
        >
      </div>
    {/if}
  {:else}
    <p class="draft-note">This message is being sent.</p>
  {/if}
{/snippet}

<article
  class="draft-card"
  class:attention={interrupted || unreadable}
  class:page-card={page}
  aria-label="Held email"
>
  {#if unreadable && sending}
    <div class="draft-head">
      <span class="micro-label"
        >Held email &middot; {interrupted ? 'send interrupted' : 'sending'}</span
      >
    </div>
    <p class="draft-note">Draft #{draft.id}'s stored record could not be read.</p>
    {@render sendingState()}
  {:else if unreadable}
    <div class="draft-head">
      <span class="micro-label">Held email &middot; unreadable</span>
    </div>
    <p class="draft-note">
      Draft #{draft.id} is held but its stored record could not be read, so it cannot be shown or sent.
      Discarding it is safe — nothing has been delivered.
    </p>
    <div class="draft-actions">
      <Button
        variant="secondary"
        size="sm"
        disabled={busy}
        onclick={() => run(() => onDiscard(draft.id))}>Discard</Button
      >
    </div>
  {:else if truncated}
    <!-- Ahead of the `sending` branch, not after it: a stub carries a status
         but no subject, so a stuck row arriving as a stub would render
         "(no subject)" — asserting the message has none on the very card whose
         job is to help find it in the Sent folder. -->
    <div class="draft-head">
      <span class="micro-label">Held email</span>
    </div>
    <p class="draft-note">Loading the held message…</p>
  {:else if sending}
    <div class="draft-head">
      <span class="micro-label"
        >Held email &middot; {interrupted ? 'send interrupted' : 'sending'}</span
      >
    </div>
    <p class="draft-line">{draft.subject || '(no subject)'}</p>
    {@render sendingState()}
  {:else if compact}
    <!-- The banner's four rows. Everything withheld here is one click away and
         nothing is withheld from what gets sent: `Send` and `Edit` read the
         full stored body, exactly as they do on the expanded card. -->
    <div class="draft-head">
      <span class="micro-label"
        ><Icon icon={Mail} size="xs" />
        {t('page.draft_card.held_for_approval', 'Held for approval')}</span
      >
      <span class="caption">{reasonLabel}</span>
    </div>
    <p class="draft-summary">{summaryLine}</p>
    <p class="draft-peek">{peek}</p>
    <div class="draft-actions">
      <Button
        variant="primary"
        size="sm"
        disabled={busy}
        onclick={() => run(() => onApprove(draft.id))}>{t('page.draft_card.send', 'Send')}</Button
      >
      {#if onEdit}
        <Button variant="secondary" size="sm" disabled={busy} onclick={startEdit}
          >{t('page.draft_card.edit', 'Edit')}</Button
        >
      {/if}
      <Button
        variant="secondary"
        size="sm"
        disabled={busy}
        onclick={() => run(() => onDiscard(draft.id))}
        >{t('page.draft_card.discard', 'Discard')}</Button
      >
      <!-- In the actions row rather than under the body: it saves the card a
           whole row, and it is where the hand already is. -->
      <button class="draft-more link-action" type="button" onclick={() => (expanded = true)}>
        {t('page.draft_card.show_whole', 'Show the whole message')}
      </button>
    </div>
  {:else}
    {#if !page}
      <div class="draft-head">
        <span class="micro-label"
          ><Icon icon={Mail} size="xs" />
          {t('page.draft_card.held_for_approval', 'Held for approval')}</span
        >
        <span class="caption">{reasonLabel}</span>
        {#if placement === 'banner'}
          <button class="draft-more link-action" type="button" onclick={() => (expanded = false)}>
            {t('page.draft_card.show_less', 'Show less')}
          </button>
        {/if}
      </div>
    {/if}

    <dl class="draft-fields kv">
      {#if draft.from_line}
        <dt>{t('page.draft_card.from', 'From')}</dt>
        <dd>{draft.from_line}</dd>
      {/if}
      <dt>{t('page.draft_card.to', 'To')}</dt>
      <dd>{(draft.to ?? []).join(', ') || t('page.draft_card.no_recipients', '(none)')}</dd>
      {#if draft.cc?.length}
        <dt>{t('page.draft_card.cc', 'Cc')}</dt>
        <dd>{draft.cc.join(', ')}</dd>
      {/if}
      {#if draft.bcc?.length}
        <dt>{t('page.draft_card.bcc', 'Bcc')}</dt>
        <dd>{draft.bcc.join(', ')}</dd>
      {/if}
      <dt>{t('page.draft_card.subject', 'Subject')}</dt>
      <dd>{draft.subject || noSubject}</dd>
      {#if draft.attachments?.length}
        <dt>{t('page.draft_card.attached', 'Attached')}</dt>
        <dd>{draft.attachments.join(', ')}</dd>
      {/if}
    </dl>

    {#if editing}
      <!-- A plain textarea rather than `TextArea`: this is a full-height
           editing surface for the message being approved, not a form field in a
           labelled row, and it sizes against the card. -->
      <textarea
        class="draft-edit"
        bind:value={editBody}
        rows="10"
        aria-label={t('page.draft_card.message_body', 'Message body')}
        disabled={busy}
      ></textarea>
      <div class="draft-actions">
        <Button variant="primary" size="sm" disabled={busy} onclick={saveEdit}
          >{t('page.draft_card.save', 'Save')}</Button
        >
        <Button variant="secondary" size="sm" disabled={busy} onclick={() => (editing = false)}
          >{t('page.draft_card.cancel', 'Cancel')}</Button
        >
      </div>
    {:else}
      {#if readable}
        <p class="caption">
          {t(
            'page.draft_card.html_caption',
            'The email is HTML. Its text is below, then the source.',
          )}
        </p>
        <!-- The untrusted-mail renderer, as MailCard renders a converted text
             part (#831): no image is drawn, a labelled link names its host. -->
        <div class="draft-body draft-text markdown">{@html textHtml}</div>
      {:else}
        <div class="draft-body">{shownBody}</div>
      {/if}
      {#if longBody}
        <button class="draft-more link-action" type="button" onclick={() => (expanded = !expanded)}>
          {expanded
            ? t('page.draft_card.show_less', 'Show less')
            : t('page.draft_card.show_whole', 'Show the whole message')}
        </button>
      {/if}

      {#if readable}
        <!-- Text nodes, never links: opening one is what a tracking address
             is waiting for. -->
        <div class="draft-urls">
          <span class="micro-label"
            >{t(
              'page.draft_card.addresses_heading',
              'Addresses this email loads or links to',
            )}</span
          >
          {#if urls.length}
            {#if loadsSomething}
              <p class="caption">
                {t(
                  'page.draft_card.loaded_caution',
                  'One marked “Loaded when opened” is fetched as soon as the email is opened, which can tell its sender it was read. A link is opened only if the reader clicks it.',
                )}
              </p>
            {/if}
            <ul class="list-reset">
              {#each urls as entry, i (i)}
                <li>
                  <Badge
                    size="sm"
                    tone="subtle"
                    variant={entry.kind === 'loaded' ? 'warn' : 'info'}
                    uppercase={false}>{KIND_LABEL[entry.kind]}</Badge
                  >
                  <span class="mono">{entry.url}</span>
                </li>
              {/each}
            </ul>
          {:else}
            <p class="caption">{t('page.draft_card.no_addresses', 'None.')}</p>
          {/if}
          {#if draft.urls_complete === false}
            <p class="caption">
              {t(
                'page.draft_card.addresses_incomplete',
                'This list may be incomplete. The HTML source below holds every address the email reaches.',
              )}
            </p>
          {/if}
        </div>
        <Disclosure summary={t('page.draft_card.html_source', 'HTML source')}>
          <div class="draft-body draft-source mono">{body}</div>
        </Disclosure>
      {/if}

      {#if actions.length > 0}
        <!-- Calendar writes are deliberately not gated, so a task can create an
             event and then have its email held. Declining without saying so
             leaves an orphan the user never hears about. Read-only: reversing
             would need a per-task ledger of reversible operations, which is its
             own feature (see the spec's Stage 5 carry-out). -->
        <div class="draft-also">
          <span class="micro-label">{t('page.draft_card.task_also', 'This task also')}</span>
          <ul>
            {#each actions as action, i (i)}
              <li>{action}</li>
            {/each}
          </ul>
        </div>
      {/if}

      <!-- On the page the row is the field tier (`control-row`), so the buttons
           take the tall control height, and each fills its share of the row. -->
      <div class="draft-actions" class:page-actions={page} class:control-row={page}>
        <Button
          variant="primary"
          size={buttonSize}
          class="draft-action"
          disabled={busy}
          onclick={() => run(() => onApprove(draft.id))}>{t('page.draft_card.send', 'Send')}</Button
        >
        {#if onEdit}
          <Button
            variant="secondary"
            size={buttonSize}
            class="draft-action"
            disabled={busy}
            onclick={startEdit}>{t('page.draft_card.edit', 'Edit')}</Button
          >
        {/if}
        <!-- `pill` on the page: the secondary's filled shape with the label at
             full contrast, since a muted Discard there read as disabled. -->
        <Button
          variant={page ? 'pill' : 'secondary'}
          size={buttonSize}
          class="draft-action"
          disabled={busy}
          onclick={() => run(() => onDiscard(draft.id))}
          >{t('page.draft_card.discard', 'Discard')}</Button
        >
      </div>
    {/if}
  {/if}
</article>

<style>
  .draft-card {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    background: var(--surface-base);
    border: 1px solid var(--border-default);
    /* The left-border cue for "this is waiting on you", shared with the
       confirmation strip this surface used to carry above the transcript and
       now with the notification panel's warning rows. */
    border-left: 3px solid var(--status-warn-fg);
    border-radius: var(--radius-card);
    /* Uniform, and the same figure `.external` and `.cmd-output` use in
       `Message.svelte`: the three are the filled blocks a turn's content column
       holds, and they have to start their text at one inset. */
    padding: var(--space-2);
    /* No `max-width` here, deliberately. The `--chat-body-max` cap belongs to
       the turn placement, where the card is one block in a message's content
       column and has to match the body above it — so it is written there
       (`Message.svelte`), beside the spacing rule scoped to that slot for the
       same reason. Carried here it also applied in `banner` placement, which is
       pane chrome spanning its container: in the chat pane's own strip the
       draft stopped 134px short of the confirmation card directly above it, at
       the one width the two most obviously wanted to agree on. That strip is
       gone, but the reasoning is what decides where the rule lives, and the
       placement it applied to is still a prop this component takes. */
  }
  /* A stuck or unreadable row is a fault to look into rather than a decision to
     take, and the colour is the only thing saying so before the text is read. */
  .draft-card.attention {
    border-left-color: var(--status-danger-fg);
  }
  .draft-head {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: var(--space-2);
    flex-wrap: wrap;
  }
  .draft-head :global(.micro-label) {
    display: inline-flex;
    align-items: center;
    gap: 0.3em;
  }
  .draft-line {
    margin: 0;
    font-size: var(--text-sm);
    color: var(--text-primary);
    overflow-wrap: anywhere;
  }
  .draft-note {
    margin: 0;
    font-size: var(--text-sm);
    color: var(--text-secondary);
  }
  /* The compact banner's two content lines. Both are single-line and clipped in
     CSS rather than cut to a character count: the card's width varies with the
     pane, and a count that fits at one width overflows or under-fills at
     another. `.draft-summary` carries the recipients and subject the fields
     grid would otherwise spend two rows on; `.draft-peek` stands in for the
     body, with its whitespace collapsed — a blank line in the source is exactly
     what made a short preview occupy three rows under `pre-wrap`. */
  .draft-summary,
  .draft-peek {
    margin: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .draft-summary {
    font-size: var(--text-sm);
    color: var(--text-primary);
  }
  .draft-peek {
    font-size: var(--text-sm);
    color: var(--text-muted);
  }
  .draft-fields {
    margin: 0;
    --kv-gap: var(--space-2);
    font-size: var(--text-sm);
  }
  .draft-fields dd {
    overflow-wrap: anywhere;
  }
  .draft-body {
    /* `white-space: pre-wrap` and a text node, never markdown: what is approved
       has to be what is sent, byte for byte, and rendering a stranger's thread
       as markup is the one thing this feature exists to avoid. */
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    font-size: var(--text-sm);
    color: var(--text-reading);
    background: var(--surface-raised);
    border-radius: var(--radius-sm);
    padding: var(--space-2);
  }
  .draft-source {
    font-size: var(--text-xs);
  }
  .draft-urls {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }
  /* On the review page the card is a card on the page, and the mail's own
     text (body and HTML source) reads as the mail's page inside it. The chat
     placements keep their surfaces. */
  .draft-card.page-card {
    background: var(--surface-card);
  }
  .page-card .draft-body {
    background: var(--surface-base);
  }
  /* Rendered markdown, whose block elements carry their own breaks. */
  .draft-text {
    white-space: normal;
  }
  .draft-urls ul {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }
  .draft-urls li {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--space-2);
    font-size: var(--text-xs);
    color: var(--text-secondary);
  }
  .draft-urls li .mono {
    min-width: 0;
    overflow-wrap: anywhere;
  }
  /* The review page: Send and Discard share the row at one weight and a
     thumb's height, and wrap to a column of their own where two do not fit
     (by the basis, not a breakpoint: the card's width cap is the slot's). */
  .page-actions {
    margin-top: var(--space-2);
  }
  .page-actions :global(.draft-action) {
    flex: 1 1 10rem;
    min-height: var(--touch-comfort);
  }
  .draft-edit {
    width: 100%;
    font: inherit;
    line-height: var(--leading-normal);
    font-size: var(--text-sm);
    color: var(--text-primary);
    background: var(--surface-raised);
    border: 1px solid var(--border-default);
    border-radius: var(--radius-sm);
    padding: var(--space-2);
    resize: vertical;
  }
  /* `center` rather than the base `flex-start`, so that in the compact card's
     actions row it sits on the buttons' centre line instead of riding up
     against their top edge. Harmless where the row is a column. */
  .draft-actions .draft-more {
    align-self: center;
  }
  /* Pushed to the far end of the head row, away from the reason caption. */
  .draft-head .draft-more {
    margin-left: auto;
  }
  .draft-more {
    align-self: flex-start;
    font-size: var(--text-xs);
  }
  .draft-also ul {
    margin: var(--space-1) 0 0;
    padding-left: var(--space-3);
    font-size: var(--text-xs);
    color: var(--text-secondary);
  }
  .draft-actions {
    display: flex;
    gap: var(--space-2);
    flex-wrap: wrap;
  }
</style>
