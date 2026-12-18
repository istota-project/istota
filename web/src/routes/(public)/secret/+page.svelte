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
   * rather than sending text nobody read. Every outcome is a fixed sentence
   * keyed on the server's state; nothing the server says is shown as text,
   * and the draft itself is text nodes only (`DraftCard`).
   */
  import { onMount } from 'svelte';
  import { page } from '$app/state';
  import { Alert, Button, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import DraftCard from '$lib/components/chat/DraftCard.svelte';
  import {
    answerDraftReview,
    draftCardShape,
    getDraftReview,
    type DraftReview,
  } from '$lib/publicApi';

  type Variant = 'info' | 'warn' | 'danger' | 'success';
  interface Notice {
    variant: Variant;
    title: string;
    body: string;
    /** The label of a button that reads the draft again, when one helps. */
    reload?: string;
  }

  const token = page.url.searchParams.get('token') ?? '';

  let loading = $state(true);
  let outcome = $state('');
  /** Whether the outcome answers a Send or Discard rather than the page load. */
  let answered = $state(false);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let csrf = $state('');
  let draft = $state<DraftReview | null>(null);
  let expires = $state('');

  const held = 'It is still waiting for your approval in !drafts and the notification bell.';

  function notice(state: string): Notice {
    switch (state) {
      case 'resolved':
        return {
          variant: 'info',
          title: 'This email isn’t waiting any more',
          body: answered
            ? 'It is being sent, or was answered somewhere else. Nothing more was done here.'
            : 'It was already sent or discarded. There is nothing more to do here.',
        };
      case 'dead':
        return {
          variant: 'warn',
          title: 'This link has expired or was already used',
          body: `Ask ${botName} for a new one.`,
        };
      case 'other_account':
        return {
          variant: 'warn',
          title: 'This link belongs to another account',
          body: 'Sign out first, or open the link where you are not signed in.',
        };
      case 'changed':
        return {
          variant: 'warn',
          title: 'This email changed',
          body: 'It was edited after this page loaded, so nothing was sent or discarded.',
          reload: 'Read it again',
        };
      case 'changed_while_sending':
        return {
          variant: 'warn',
          title: 'This email changed',
          body: `It was edited while it was being sent, so nothing was sent. This link is used up. ${held}`,
        };
      case 'sent':
        return {
          variant: 'success',
          title: 'Sent',
          body: 'The email is on its way. You can close this page.',
        };
      case 'discarded':
        return {
          variant: 'success',
          title: 'Discarded',
          body: 'Nothing was sent. You can close this page.',
        };
      case 'send_failed':
        return {
          variant: 'danger',
          title: 'This email couldn’t be sent',
          body: `${held} This link is used up.`,
        };
      case 'sent_unrecorded':
        return {
          variant: 'danger',
          title: 'Sent, but not recorded',
          body: 'The email went out, but recording it failed. Do not send it again.',
        };
      case 'expired':
      case 'forbidden':
      case 'invalid_request':
        return {
          variant: 'warn',
          title: 'This page was interrupted',
          body: 'Nothing was sent or discarded. Read the email again and answer from there.',
          reload: 'Read it again',
        };
      case 'unreachable':
        return {
          variant: 'danger',
          title: `Couldn’t reach ${botName}`,
          body: answered
            ? 'The answer may not have arrived. Read the email again to see whether it is still waiting.'
            : 'Check the connection and try again.',
          reload: answered ? 'Read it again' : 'Try again',
        };
      default:
        return {
          variant: 'danger',
          title: 'Something went wrong',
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
    answered = true;
    outcome = result.state;
    return result.state === 'sent' || result.state === 'discarded';
  }

  onMount(() => {
    void load();
  });

  const shown = $derived(outcome && outcome !== 'pending' ? notice(outcome) : null);
</script>

{#if loading}
  <PageLoading />
{:else}
  <PublicPage
    {botName}
    {mark}
    title="An email waiting for your approval"
    description={draft && outcome === 'pending'
      ? `${botName} is holding this email until you send it or discard it.`
      : undefined}
  >
    {#if shown}
      <Alert variant={shown.variant} title={shown.title} role={answered ? 'status' : 'note'}>
        {#snippet children()}<p>{shown.body}</p>{/snippet}
        {#snippet actions()}
          {#if shown.reload}
            <Button variant="secondary" size="sm" onclick={load}>{shown.reload}</Button>
          {/if}
        {/snippet}
      </Alert>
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
