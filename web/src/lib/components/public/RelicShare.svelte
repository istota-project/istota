<script lang="ts">
  /**
   * A link that shares a relic with other people (`relic_share`), signed out:
   * the page behind the link the assistant sends when it was asked to share
   * one. `routes/(public)/secret` renders it once the address's token turns out
   * to be one.
   *
   * The link is for the version it was made for, and the preview and the source
   * it offers are of that version, so what is shared is what could be looked
   * at. Sharing is the button's POST, because chat apps fetch a link to preview
   * it.
   *
   * Every fixed string goes through `t` with its English beside its id, as in
   * `GoogleLink`.
   */
  import { onMount } from 'svelte';
  import { Alert, Button, CopyField, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import ShareChoices from '$lib/components/relics/ShareChoices.svelte';
  import { translator, type Strings } from '$lib/i18n/strings';
  import {
    answerRelicShare,
    getRelicShare,
    webAddress,
    type RelicToShare,
    type ShareDays,
    type ShareVersion,
  } from '$lib/publicApi';

  interface Props {
    /** The link's token, from the page's address. */
    token: string;
  }

  let { token }: Props = $props();

  interface Notice {
    heading: string;
    variant: 'info' | 'warn' | 'danger';
    body: string;
    /** The label of a button that reads the link again, when one helps. */
    reload?: string;
  }

  let loading = $state(true);
  let outcome = $state('');
  /** Whether the outcome answers a button rather than the page load. */
  let answered = $state(false);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let csrf = $state('');
  let relic = $state<RelicToShare | null>(null);
  let expires = $state('');
  let caution = $state<string | null>(null);
  let version = $state<ShareVersion>('this');
  let days = $state<ShareDays>('30');
  let address = $state('');
  let sent = $state(false);
  let busy = $state<'share' | 'cancel' | null>(null);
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

  function notice(state: string): Notice {
    const openAgain = t(
      'page.relic_share.open_again',
      'Nothing was shared. Open the link again and try again.',
    );
    const openLinkAgain = t('page.relic_share.open_link_again', 'Open the link again');
    const tryAgain = t('page.relic_share.try_again', 'Try again');
    switch (state) {
      case 'cancelled':
        return {
          heading: t('page.relic_share.cancelled_heading', 'Link cancelled'),
          variant: 'info',
          body: t(
            'page.relic_share.cancelled_body',
            'Nothing was shared. You can close this page.',
          ),
        };
      case 'changed':
        return {
          heading: t('page.relic_share.changed_heading', 'The page has changed'),
          variant: 'warn',
          body: t(
            'page.relic_share.changed_body',
            'It is no longer the version this link was made for, so nothing was shared. Ask {bot_name} for a new link.',
            { bot_name: botName },
          ),
        };
      case 'dead':
        return {
          heading: t('page.relic_share.dead_heading', 'This link has expired or was already used'),
          variant: 'warn',
          body: t('page.relic_share.dead_body', 'Ask {bot_name} for a new one.', {
            bot_name: botName,
          }),
        };
      case 'other_account':
        return {
          heading: t(
            'page.relic_share.other_account_heading',
            'This link belongs to another account',
          ),
          variant: 'warn',
          body: t(
            'page.relic_share.other_account_body',
            'Sign out first, or open the link where you are not signed in.',
          ),
        };
      case 'expired':
      case 'forbidden':
      case 'invalid_request':
        return {
          heading: t('page.relic_share.interrupted_heading', 'This page was interrupted'),
          variant: 'warn',
          body: openAgain,
          reload: openLinkAgain,
        };
      case 'unreachable':
        return {
          heading: t('page.relic_share.unreachable_heading', 'Couldn’t reach {bot_name}', {
            bot_name: botName,
          }),
          variant: 'danger',
          body: answered
            ? t(
                'page.relic_share.unreachable_answered',
                'The page may be shared already. Open the link again to see whether it still works.',
              )
            : t('page.relic_share.unreachable_body', 'Check the connection and try again.'),
          reload: answered ? openLinkAgain : tryAgain,
        };
      default:
        return {
          heading: t('page.relic_share.error_heading', 'Something went wrong'),
          variant: 'danger',
          body: answered ? openAgain : t('page.relic_share.error_body', 'Try again in a moment.'),
          reload: answered ? openLinkAgain : tryAgain,
        };
    }
  }

  async function load() {
    loading = true;
    answered = false;
    const view = await getRelicShare(token);
    adopt(view);
    botName = view.bot_name ?? botName;
    mark = view.mark ?? null;
    csrf = view.csrf ?? '';
    relic = view.relic ?? null;
    expires = view.expires ?? '';
    caution = view.caution ?? null;
    outcome = view.state === 'pending' && !relic?.title ? 'error' : view.state;
    loading = false;
  }

  async function answer(action: 'share' | 'cancel') {
    if (busy) return;
    busy = action;
    const result = await answerRelicShare(token, action, { version, days }, csrf);
    adopt(result);
    busy = null;
    answered = true;
    address = webAddress(result.address) ?? '';
    sent = result.sent === true;
    outcome = result.state === 'shared' && !address ? 'error' : result.state;
  }

  onMount(() => {
    void load();
  });

  const shown = $derived(
    outcome && outcome !== 'pending' && outcome !== 'shared' ? notice(outcome) : null,
  );
  const heading = $derived(
    shown
      ? shown.heading
      : outcome === 'shared'
        ? t('page.relic_share.shared_heading', 'The page is shared')
        : t('page.relic_share.heading', 'Share this page'),
  );
</script>

{#if loading}
  <PageLoading />
{:else}
  <PublicPage {botName} {mark} title={heading} {t} {lang}>
    {#if shown}
      <Alert variant={shown.variant} role={answered ? 'status' : 'note'}>
        {#snippet children()}
          <p class="notice-body">{shown.body}</p>
        {/snippet}
      </Alert>
      {#if shown.reload}
        <div class="link-actions control-row">
          <Button variant="primary" size="md" onclick={load}>{shown.reload}</Button>
        </div>
      {/if}
    {:else if outcome === 'shared'}
      <CopyField
        label={t('page.relic_share.address', 'Link to the page')}
        value={address}
        monospace
      />
      <p class="link-help" role="status">
        {sent
          ? t(
              'page.relic_share.shared_in_chat',
              'Anyone with this link can open the page. {bot_name} sends it to your chat as well.',
              { bot_name: botName },
            )
          : t(
              'page.relic_share.shared_here',
              'Anyone with this link can open the page. Copy it now.',
            )}
      </p>
      <p class="link-help caption">
        {t(
          'page.relic_share.stop_help',
          'To stop sharing, use the web app, under Files > Relics, or ask {bot_name}.',
          { bot_name: botName },
        )}
      </p>
    {:else if relic}
      <dl class="kv link-summary">
        <dt>{t('page.relic_share.page', 'Page')}</dt>
        <dd>{relic.title}</dd>
        <dt>{t('page.relic_share.expires', 'Link expires')}</dt>
        <dd>{expires}</dd>
      </dl>
      {#if caution}
        <Alert variant="warn" role="note">
          {#snippet children()}
            <p class="notice-body">{caution}</p>
          {/snippet}
        </Alert>
      {/if}
      <ShareChoices
        {botName}
        preview={relic.preview}
        source={relic.source}
        {t}
        bind:version
        bind:days
      />
      {#if relic.shared}
        <p class="link-help caption">
          {t(
            'page.relic_share.already',
            'This page is shared already. Sharing it again keeps the same link and uses these choices.',
          )}
        </p>
      {/if}
      <div class="link-actions control-row">
        <Button
          variant="primary"
          size="md"
          loading={busy === 'share'}
          loadingLabel={t('page.relic_share.sharing', 'Sharing…')}
          disabled={busy === 'cancel'}
          onclick={() => answer('share')}>{t('page.relic_share.share', 'Share')}</Button
        >
        <Button
          variant="secondary"
          size="md"
          loading={busy === 'cancel'}
          loadingLabel={t('page.relic_share.cancelling', 'Cancelling…')}
          disabled={busy === 'share'}
          onclick={() => answer('cancel')}
          >{t('page.relic_share.cancel_link', 'Cancel this link')}</Button
        >
      </div>
    {/if}
  </PublicPage>
{/if}

<style>
  .notice-body,
  .link-help {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .link-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }
  /* The thumb height of the other link pages' buttons, at one weight per row. */
  .link-actions :global(button) {
    flex: 1 1 10rem;
    min-height: var(--touch-comfort);
  }
  .link-summary {
    margin: 0;
  }
  .link-summary dd {
    overflow-wrap: anywhere;
  }
</style>
