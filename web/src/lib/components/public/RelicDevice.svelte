<script lang="ts">
  /**
   * A link that lets one device open a relic (`relic_device`), signed out:
   * the page behind the link the assistant sends after it made something.
   * `routes/(public)/secret` renders it once the address's token turns out to
   * be one.
   *
   * Allowing is the button's POST, because chat apps fetch a link to preview
   * it. The answer sets a cookie that is sent to the relic's own address and
   * nowhere else, so a browser that was let in before is recognised by asking
   * there (`relicOpensHere`): it goes straight on, and the link stays unused.
   *
   * Every fixed string goes through `t` with its English beside its id, as in
   * `GoogleLink`.
   */
  import { onMount } from 'svelte';
  import { Alert, Button, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import { translator, type Strings } from '$lib/i18n/strings';
  import {
    answerRelicDevice,
    getRelicDevice,
    relicOpensHere,
    webAddress,
    type RelicLink,
  } from '$lib/publicApi';

  interface Props {
    /** The link's token, from the page's address. */
    token: string;
    /** How to leave for the relic. Injected only so a test can see the address. */
    navigate?: (url: string) => void;
  }

  let {
    token,
    navigate = (url: string) => {
      window.location.replace(url);
    },
  }: Props = $props();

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
  let relic = $state<RelicLink | null>(null);
  let expires = $state('');
  let caution = $state<string | null>(null);
  let busy = $state<'allow' | 'cancel' | null>(null);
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
      'page.relic_device.open_again',
      'No device was let in. Open the link again and try again.',
    );
    const openLinkAgain = t('page.relic_device.open_link_again', 'Open the link again');
    const tryAgain = t('page.relic_device.try_again', 'Try again');
    switch (state) {
      case 'cancelled':
        return {
          heading: t('page.relic_device.cancelled_heading', 'Link cancelled'),
          variant: 'info',
          body: t(
            'page.relic_device.cancelled_body',
            'No device was let in. You can close this page.',
          ),
        };
      case 'used':
        return {
          heading: t('page.relic_device.used_heading', 'This link was already used'),
          variant: 'warn',
          body: t(
            'page.relic_device.used_body',
            'It opened the page in another browser. Ask {bot_name} for a new link to open it here.',
            { bot_name: botName },
          ),
        };
      case 'too_many':
        return {
          heading: t('page.relic_device.too_many_heading', 'Too many devices'),
          variant: 'warn',
          body: t(
            'page.relic_device.too_many_body',
            'Ten devices can open this page already. Remove one in the web app, under Files > Relics, then open this link again.',
          ),
          reload: openLinkAgain,
        };
      case 'dead':
        return {
          heading: t('page.relic_device.dead_heading', 'This link has expired or was already used'),
          variant: 'warn',
          body: t('page.relic_device.dead_body', 'Ask {bot_name} for a new one.', {
            bot_name: botName,
          }),
        };
      case 'other_account':
        return {
          heading: t(
            'page.relic_device.other_account_heading',
            'This link belongs to another account',
          ),
          variant: 'warn',
          body: t(
            'page.relic_device.other_account_body',
            'Sign out first, or open the link where you are not signed in.',
          ),
        };
      case 'expired':
      case 'forbidden':
      case 'invalid_request':
        return {
          heading: t('page.relic_device.interrupted_heading', 'This page was interrupted'),
          variant: 'warn',
          body: openAgain,
          reload: openLinkAgain,
        };
      case 'unreachable':
        return {
          heading: t('page.relic_device.unreachable_heading', 'Couldn’t reach {bot_name}', {
            bot_name: botName,
          }),
          variant: 'danger',
          body: answered
            ? t(
                'page.relic_device.unreachable_answered',
                'The link may already be used. Open it again to see whether it still works.',
              )
            : t('page.relic_device.unreachable_body', 'Check the connection and try again.'),
          reload: answered ? openLinkAgain : tryAgain,
        };
      default:
        return {
          heading: t('page.relic_device.error_heading', 'Something went wrong'),
          variant: 'danger',
          body: answered ? openAgain : t('page.relic_device.error_body', 'Try again in a moment.'),
          reload: answered ? openLinkAgain : tryAgain,
        };
    }
  }

  async function load() {
    loading = true;
    answered = false;
    const view = await getRelicDevice(token);
    adopt(view);
    botName = view.bot_name ?? botName;
    mark = view.mark ?? null;
    csrf = view.csrf ?? '';
    relic = view.relic ?? null;
    expires = view.expires ?? '';
    caution = view.caution ?? null;
    outcome = view.state === 'pending' && !relic?.title ? 'error' : view.state;
    const address = webAddress(relic?.address);
    if (address && (await relicOpensHere(address))) {
      navigate(address);
      return;
    }
    loading = false;
  }

  async function answer(action: 'allow' | 'cancel') {
    if (busy) return;
    busy = action;
    const result = await answerRelicDevice(token, action, csrf);
    adopt(result);
    const address = result.state === 'redirect' ? webAddress(result.redirect) : null;
    if (address) {
      // The link is spent, so the button stays busy until the browser has left.
      navigate(address);
      return;
    }
    busy = null;
    answered = true;
    outcome = result.state === 'redirect' ? 'error' : result.state;
  }

  onMount(() => {
    void load();
  });

  const shown = $derived(outcome && outcome !== 'pending' ? notice(outcome) : null);
  const heading = $derived(
    shown ? shown.heading : t('page.relic_device.heading', 'Open on this device'),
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
    {:else if relic}
      <dl class="kv link-summary">
        <dt>{t('page.relic_device.page', 'Page')}</dt>
        <dd>{relic.title}</dd>
        <dt>{t('page.relic_device.expires', 'Link expires')}</dt>
        <dd>{expires}</dd>
      </dl>
      {#if caution}
        <Alert variant="warn" role="note">
          {#snippet children()}
            <p class="notice-body">{caution}</p>
          {/snippet}
        </Alert>
      {/if}
      <p class="link-help">
        {t(
          'page.relic_device.help',
          'From then on this browser opens the page without signing in. It gets access to nothing else in {bot_name}.',
          { bot_name: botName },
        )}
      </p>
      <div class="link-actions control-row">
        <Button
          variant="primary"
          size="md"
          loading={busy === 'allow'}
          loadingLabel={t('page.relic_device.opening', 'Opening…')}
          disabled={busy === 'cancel'}
          onclick={() => answer('allow')}
          >{t('page.relic_device.open', 'Open on this device')}</Button
        >
        <Button
          variant="secondary"
          size="md"
          loading={busy === 'cancel'}
          loadingLabel={t('page.relic_device.cancelling', 'Cancelling…')}
          disabled={busy === 'allow'}
          onclick={() => answer('cancel')}
          >{t('page.relic_device.cancel_link', 'Cancel this link')}</Button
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
