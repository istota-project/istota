<script lang="ts">
  /**
   * A one-use secret link, signed out: today the held-mail review link
   * (`draft_review`). The web server answers `/istota/secret?token=` with this
   * document for that intent only; credential and Google-connect links still
   * get its server-rendered forms at the same address.
   *
   * The token comes from the address. The view (`getDraftReview`) brings the
   * draft, the bot's name and mark, and the CSRF token Send and Discard post
   * back with the digest of what was shown, so an edit in between refuses
   * rather than sending text nobody read. Every outcome is a fixed heading and
   * sentence keyed on the server's state; nothing the server says is shown as
   * text, and the draft is `DraftCard`'s to render.
   *
   * A dead link says nothing about the draft behind it: an unknown token, a
   * used one and an expired one get the same words, so a guess learns nothing.
   */
  import { onMount } from 'svelte';
  import { page } from '$app/state';
  import { Alert, Button, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import DraftCard from '$lib/components/chat/DraftCard.svelte';
  import { holdReasonLabel } from '$lib/components/chat/holdReason';
  import {
    answerDraftReview,
    draftCardShape,
    getDraftReview,
    type DraftReview,
  } from '$lib/publicApi';

  type Variant = 'info' | 'warn' | 'danger' | 'success';
  interface Notice {
    /** The page's heading, and with the bot's name its tab title. */
    heading: string;
    variant: Variant;
    body: string;
    /** A second, quieter line. */
    after?: string;
    /** The label of a button that reads the draft again, when one helps. */
    reload?: string;
  }

  const PENDING_HEADING = 'An email waiting for your approval';
  const token = page.url.searchParams.get('token') ?? '';

  let loading = $state(true);
  let outcome = $state('');
  /** Whether the outcome answers a Send or Discard rather than the page load. */
  let answered = $state(false);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let csrf = $state('');
  let draft = $state<DraftReview | null>(null);
  /** The draft an answer was about, kept for the result's words. */
  let answeredDraft = $state<DraftReview | null>(null);
  let expires = $state('');

  const held = 'It is still waiting for your approval in !drafts and the notification bell.';

  /** The subject in quotes, or "the email" without one. */
  function named(d: DraftReview | null): string {
    return d?.subject ? `“${d.subject}”` : 'the email';
  }

  /** Who it was for, as the card names them: To and Cc, never Bcc. */
  function recipients(d: DraftReview | null): string {
    return d ? [...d.to, ...d.cc].join(', ') || 'no one' : 'no one';
  }

  function notice(state: string): Notice {
    switch (state) {
      case 'resolved':
        return {
          heading: 'This email isn’t waiting any more',
          variant: 'info',
          body: answered
            ? 'It is being sent, or was answered somewhere else. Nothing more was done here.'
            : 'It was already sent or discarded. There is nothing more to do here.',
        };
      case 'dead':
        return {
          heading: 'This link can’t be used',
          variant: 'warn',
          body: 'It was already used, or it has expired.',
          after:
            'If the email is still waiting, answer it from the notification bell, its card in web chat, or with !drafts.',
        };
      case 'other_account':
        return {
          heading: 'This link belongs to another account',
          variant: 'warn',
          body: 'Sign out first, or open the link where you are not signed in.',
        };
      case 'changed':
        return {
          heading: 'This email changed',
          variant: 'warn',
          body: 'It was edited after this page loaded, so nothing was sent or discarded.',
          reload: 'Read it again',
        };
      case 'changed_while_sending':
        return {
          heading: 'This email changed',
          variant: 'warn',
          body: 'It was edited while it was being sent, so nothing was sent. This link is used up.',
          after: held,
        };
      case 'sent':
        return {
          heading: 'Email sent',
          variant: 'success',
          body: `Sent ${named(answeredDraft)} to ${recipients(answeredDraft)}.`,
          after: 'You can close this page.',
        };
      case 'discarded':
        return {
          heading: 'Email discarded',
          variant: 'success',
          body: `Discarded ${named(answeredDraft)}. Nothing was sent to ${recipients(answeredDraft)}.`,
          after: 'You can close this page.',
        };
      case 'send_failed':
        return {
          heading: 'This email couldn’t be sent',
          variant: 'danger',
          body: 'Nothing was sent, and this link is used up.',
          after: held,
        };
      case 'sent_unrecorded':
        return {
          heading: 'Sent, but not recorded',
          variant: 'danger',
          body: 'The email went out, but recording it failed. Do not send it again.',
        };
      case 'expired':
      case 'forbidden':
      case 'invalid_request':
        return {
          heading: 'This page was interrupted',
          variant: 'warn',
          body: 'Nothing was sent or discarded. Read the email again and answer from there.',
          reload: 'Read it again',
        };
      case 'unreachable':
        return {
          heading: `Couldn’t reach ${botName}`,
          variant: 'danger',
          body: answered
            ? 'The answer may not have arrived. Read the email again to see whether it is still waiting.'
            : 'Check the connection and try again.',
          reload: answered ? 'Read it again' : 'Try again',
        };
      default:
        return {
          heading: 'Something went wrong',
          variant: 'danger',
          body: answered
            ? 'Read the email again to see whether it is still waiting.'
            : 'Try again in a moment.',
          reload: answered ? 'Read it again' : 'Try again',
        };
    }
  }

  async function load() {
    loading = true;
    answered = false;
    if (!token) {
      outcome = 'dead';
      loading = false;
      return;
    }
    const view = await getDraftReview(token);
    botName = view.bot_name ?? botName;
    mark = view.mark ?? null;
    csrf = view.csrf ?? '';
    draft = view.state === 'pending' && view.draft ? view.draft : null;
    expires = view.expires ?? '';
    outcome = draft ? 'pending' : view.state === 'pending' ? 'error' : view.state;
    loading = false;
  }

  async function answer(action: 'send' | 'discard'): Promise<boolean> {
    if (!draft) return false;
    const result = await answerDraftReview(token, action, draft.digest, csrf);
    answeredDraft = draft;
    answered = true;
    outcome = result.state;
    return result.state === 'sent' || result.state === 'discarded';
  }

  onMount(() => {
    void load();
  });

  const shown = $derived(outcome && outcome !== 'pending' ? notice(outcome) : null);
  const heading = $derived(shown ? shown.heading : PENDING_HEADING);
  const lead = $derived(
    !shown && draft ? `Held because ${holdReasonLabel(draft.hold_reason)}.` : undefined,
  );
</script>

{#if loading}
  <PageLoading />
{:else}
  <PublicPage {botName} {mark} title={heading} {lead}>
    {#if shown}
      <!-- No title and no actions: the page heading names the state, and an
           Alert given either draws a head row that would sit empty here. -->
      <Alert variant={shown.variant} role={answered ? 'status' : 'note'}>
        {#snippet children()}
          <p class="notice-body">{shown.body}</p>
          {#if shown.after}<p class="notice-after">{shown.after}</p>{/if}
        {/snippet}
      </Alert>
      {#if shown.reload}
        <div class="notice-actions control-row">
          <Button variant="primary" size="md" onclick={load}>{shown.reload}</Button>
        </div>
      {/if}
    {:else if draft}
      <DraftCard
        draft={draftCardShape(draft)}
        placement="page"
        onApprove={() => answer('send')}
        onDiscard={() => answer('discard')}
      />
      {#if expires}
        <p class="caption">This link works once, until {expires}.</p>
      {/if}
    {/if}
  </PublicPage>
{/if}

<style>
  .notice-body {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .notice-after {
    margin: var(--space-2) 0 0;
    color: var(--text-secondary);
  }
  .notice-actions {
    display: flex;
  }
  /* The same weight and thumb height as the draft's Send and Discard. */
  .notice-actions :global(button) {
    flex: 1 1 10rem;
    min-height: var(--touch-comfort);
  }
</style>
