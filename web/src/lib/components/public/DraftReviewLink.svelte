<script lang="ts">
  /**
   * The held-mail review link (`draft_review`), signed out: what
   * `routes/(public)/secret` renders once the address's token turns out to be
   * one.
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
   *
   * Every fixed string goes through `t` with its English beside its id. An
   * answer that knows the link's user carries `lang` and the page's `strings`
   * (translated templates); the page keeps the last ones it got, so a dead
   * answer after a translated page, which carries none, does not turn it back
   * to English, and sets `<html lang>` through `PublicPage`.
   */
  import { onMount } from 'svelte';
  import { Alert, Button, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import DraftCard from '$lib/components/chat/DraftCard.svelte';
  import { holdReasonLabel } from '$lib/components/chat/holdReason';
  import { translator, type Strings } from '$lib/i18n/strings';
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

  interface Props {
    /** The link's token, from the page's address. */
    token: string;
  }

  let { token }: Props = $props();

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
  let lang = $state<string | undefined>(undefined);
  let strings = $state<Strings | undefined>(undefined);
  const t = $derived(translator(strings));

  /** Take an answer's language, when it carries one; keep the last otherwise. */
  function adopt(answer: { lang?: string; strings?: Strings }) {
    if (answer.strings) {
      strings = answer.strings;
      lang = answer.lang;
    }
  }

  /** The subject in quotes, or "the email" without one. */
  function named(d: DraftReview | null): string {
    return d?.subject
      ? t('page.draft_review.email_named', '“{subject}”', { subject: d.subject })
      : t('page.draft_review.email_unnamed', 'the email');
  }

  /** Who it was for, as the card names them: To and Cc, never Bcc. */
  function recipients(d: DraftReview | null): string {
    const shown = d ? [...d.to, ...d.cc].join(', ') : '';
    return shown || t('page.draft_review.no_one', 'no one');
  }

  function notice(state: string): Notice {
    const held = t(
      'page.draft_review.still_waiting',
      'It is still waiting for your approval in !drafts and the notification bell.',
    );
    const readAgain = t('page.draft_review.read_again', 'Read it again');
    const tryAgain = t('page.draft_review.try_again', 'Try again');
    switch (state) {
      case 'resolved':
        return {
          heading: t('page.draft_review.resolved_heading', 'This email isn’t waiting any more'),
          variant: 'info',
          body: answered
            ? t(
                'page.draft_review.resolved_answered',
                'It is being sent, or was answered somewhere else. Nothing more was done here.',
              )
            : t(
                'page.draft_review.resolved_body',
                'It was already sent or discarded. There is nothing more to do here.',
              ),
        };
      case 'dead':
        return {
          heading: t('page.draft_review.dead_heading', 'This link can’t be used'),
          variant: 'warn',
          body: t('page.draft_review.dead_body', 'It was already used, or it has expired.'),
          after: t(
            'page.draft_review.dead_after',
            'If the email is still waiting, answer it from the notification bell, its card in web chat, or with !drafts.',
          ),
        };
      case 'other_account':
        return {
          heading: t(
            'page.draft_review.other_account_heading',
            'This link belongs to another account',
          ),
          variant: 'warn',
          body: t(
            'page.draft_review.other_account_body',
            'Sign out first, or open the link where you are not signed in.',
          ),
        };
      case 'changed':
        return {
          heading: t('page.draft_review.changed_heading', 'This email changed'),
          variant: 'warn',
          body: t(
            'page.draft_review.changed_body',
            'It was edited after this page loaded, so nothing was sent or discarded.',
          ),
          reload: readAgain,
        };
      case 'changed_while_sending':
        return {
          heading: t('page.draft_review.changed_heading', 'This email changed'),
          variant: 'warn',
          body: t(
            'page.draft_review.changed_while_sending_body',
            'It was edited while it was being sent, so nothing was sent. This link is used up.',
          ),
          after: held,
        };
      case 'sent':
        return {
          heading: t('page.draft_review.sent_heading', 'Email sent'),
          variant: 'success',
          body: t('page.draft_review.sent_body', 'Sent {email} to {recipients}.', {
            email: named(answeredDraft),
            recipients: recipients(answeredDraft),
          }),
          after: t('page.draft_review.close_page', 'You can close this page.'),
        };
      case 'discarded':
        return {
          heading: t('page.draft_review.discarded_heading', 'Email discarded'),
          variant: 'success',
          body: t(
            'page.draft_review.discarded_body',
            'Discarded {email}. Nothing was sent to {recipients}.',
            { email: named(answeredDraft), recipients: recipients(answeredDraft) },
          ),
          after: t('page.draft_review.close_page', 'You can close this page.'),
        };
      case 'send_failed':
        return {
          heading: t('page.draft_review.send_failed_heading', 'This email couldn’t be sent'),
          variant: 'danger',
          body: t(
            'page.draft_review.send_failed_body',
            'Nothing was sent, and this link is used up.',
          ),
          after: held,
        };
      case 'sent_unrecorded':
        return {
          heading: t('page.draft_review.sent_unrecorded_heading', 'Sent, but not recorded'),
          variant: 'danger',
          body: t(
            'page.draft_review.sent_unrecorded_body',
            'The email went out, but recording it failed. Do not send it again.',
          ),
        };
      case 'expired':
      case 'forbidden':
      case 'invalid_request':
        return {
          heading: t('page.draft_review.interrupted_heading', 'This page was interrupted'),
          variant: 'warn',
          body: t(
            'page.draft_review.interrupted_body',
            'Nothing was sent or discarded. Read the email again and answer from there.',
          ),
          reload: readAgain,
        };
      case 'unreachable':
        return {
          heading: t('page.draft_review.unreachable_heading', 'Couldn’t reach {bot_name}', {
            bot_name: botName,
          }),
          variant: 'danger',
          body: answered
            ? t(
                'page.draft_review.unreachable_answered',
                'The answer may not have arrived. Read the email again to see whether it is still waiting.',
              )
            : t('page.draft_review.unreachable_body', 'Check the connection and try again.'),
          reload: answered ? readAgain : tryAgain,
        };
      default:
        return {
          heading: t('page.draft_review.error_heading', 'Something went wrong'),
          variant: 'danger',
          body: answered
            ? t(
                'page.draft_review.error_answered',
                'Read the email again to see whether it is still waiting.',
              )
            : t('page.draft_review.error_body', 'Try again in a moment.'),
          reload: answered ? readAgain : tryAgain,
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
    adopt(view);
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
    adopt(result);
    answeredDraft = draft;
    answered = true;
    outcome = result.state;
    return result.state === 'sent' || result.state === 'discarded';
  }

  onMount(() => {
    void load();
  });

  const shown = $derived(outcome && outcome !== 'pending' ? notice(outcome) : null);
  const heading = $derived(
    shown
      ? shown.heading
      : t('page.draft_review.pending_heading', 'An email waiting for your approval'),
  );
  const tagline = $derived(
    !shown && draft
      ? t('page.draft_review.held_because', 'Held because {reason}.', {
          reason: holdReasonLabel(draft.hold_reason, t),
        })
      : undefined,
  );
</script>

{#if loading}
  <PageLoading />
{:else}
  <PublicPage {botName} {mark} title={heading} {tagline} {t} {lang} wide>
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
        {t}
        onApprove={() => answer('send')}
        onDiscard={() => answer('discard')}
      />
      {#if expires}
        <p class="caption">
          {t('page.draft_review.expires', 'This link works once, until {expires}.', { expires })}
        </p>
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
