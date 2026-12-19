<script lang="ts">
  /**
   * A Google connect link (`google_connect`), signed out: the one-use page
   * that sends the user to Google's consent screen for the services their
   * account has selected, so the token lands on their account without a
   * sign-in. `routes/(public)/secret` renders it once the address's token
   * turns out to be one.
   *
   * The view (`getGoogleLink`) brings the account, the services the consent
   * would ask for, the expiry, the caution a link not asked for cleanly
   * carries, the bot's name and mark, and the CSRF token Continue and Cancel
   * this link post back. Continue answers Google's address, chosen by the
   * server alone; the page only navigates to it. Every other outcome is a
   * fixed heading and sentence keyed on the server's state.
   *
   * Every fixed string goes through `t` with its English beside its id. An
   * answer that knows the link's user carries `lang` and the page's `strings`,
   * and the access levels and the caution come already in that language; the
   * page keeps the last strings it got. Service names are Google's and stay.
   */
  import { onMount } from 'svelte';
  import { ExternalLink } from '@lucide/svelte';
  import { Alert, Button, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import { translator, type Strings } from '$lib/i18n/strings';
  import { answerGoogleLink, getGoogleLink, webAddress, type GoogleLink } from '$lib/publicApi';

  interface Props {
    /** The link's token, from the page's address. */
    token: string;
    /**
     * How to leave for Google. Injected only so a test can see the address:
     * jsdom refuses a real navigation, and the navigation is the behaviour.
     */
    navigate?: (url: string) => void;
  }

  let {
    token,
    navigate = (url: string) => {
      window.location.assign(url);
    },
  }: Props = $props();

  type Variant = 'info' | 'warn' | 'danger' | 'success';
  interface Notice {
    heading: string;
    variant: Variant;
    body: string;
    /** The label of a button that reads the link again, when one helps. */
    reload?: string;
  }

  let loading = $state(true);
  let outcome = $state('');
  /** Whether the outcome answers Continue or a cancel rather than the page load. */
  let answered = $state(false);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let csrf = $state('');
  let google = $state<GoogleLink | null>(null);
  let expires = $state('');
  let caution = $state<string | null>(null);
  let busy = $state<'connect' | 'cancel' | null>(null);
  /** Set once Continue has an address: the page is on its way to Google. */
  let leaving = $state(false);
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
    const connectAgain = t(
      'page.google.connect_again',
      'Nothing was connected. Open the link again and try again.',
    );
    const openLinkAgain = t('page.google.open_link_again', 'Open the link again');
    const tryAgain = t('page.google.try_again', 'Try again');
    switch (state) {
      case 'cancelled':
        return {
          heading: t('page.google.cancelled_heading', 'Link cancelled'),
          variant: 'info',
          body: t('page.google.cancelled_body', 'Nothing was connected. You can close this page.'),
        };
      case 'unavailable':
        return {
          heading: t('page.google.unavailable_heading', 'Google isn’t set up here'),
          variant: 'warn',
          body: t(
            'page.google.unavailable_body',
            'Ask whoever runs {bot_name} to set up Google Workspace. This link still works until it expires.',
            { bot_name: botName },
          ),
        };
      case 'no_services':
        return {
          heading: t('page.google.no_services_heading', 'Choose Google services first'),
          variant: 'warn',
          body: t(
            'page.google.no_services_body',
            'No Google services are selected for this account. Choose them in Settings, Connections, then open this link again.',
          ),
        };
      case 'google_unreachable':
        return {
          heading: t('page.google.google_unreachable_heading', 'Google couldn’t be reached'),
          variant: 'danger',
          body: t(
            'page.google.google_unreachable_body',
            'Nothing was connected. Try this link again in a minute.',
          ),
          reload: openLinkAgain,
        };
      case 'dead':
        return {
          heading: t('page.google.dead_heading', 'This link has expired or was already used'),
          variant: 'warn',
          body: t('page.google.dead_body', 'Ask {bot_name} for a new one.', { bot_name: botName }),
        };
      case 'other_account':
        return {
          heading: t('page.google.other_account_heading', 'This link belongs to another account'),
          variant: 'warn',
          body: t(
            'page.google.other_account_body',
            'Sign out first, or open the link where you are not signed in.',
          ),
        };
      case 'expired':
        return {
          heading: t('page.google.expired_heading', 'This form expired'),
          variant: 'warn',
          body: connectAgain,
          reload: openLinkAgain,
        };
      case 'forbidden':
      case 'invalid_request':
        return {
          heading: t('page.google.interrupted_heading', 'This form was interrupted'),
          variant: 'warn',
          body: connectAgain,
          reload: openLinkAgain,
        };
      case 'unreachable':
        return {
          heading: t('page.google.unreachable_heading', 'Couldn’t reach {bot_name}', {
            bot_name: botName,
          }),
          variant: 'danger',
          body: answered
            ? t(
                'page.google.unreachable_answered',
                'The link may already be used. Open it again to see whether it still works.',
              )
            : t('page.google.unreachable_body', 'Check the connection and try again.'),
          reload: answered ? openLinkAgain : tryAgain,
        };
      default:
        return {
          heading: t('page.google.error_heading', 'Something went wrong'),
          variant: 'danger',
          body: answered ? connectAgain : t('page.google.error_body', 'Try again in a moment.'),
          reload: answered ? openLinkAgain : tryAgain,
        };
    }
  }

  async function load() {
    loading = true;
    answered = false;
    const view = await getGoogleLink(token);
    adopt(view);
    botName = view.bot_name ?? botName;
    mark = view.mark ?? null;
    csrf = view.csrf ?? '';
    google = view.state === 'pending' && view.google ? view.google : null;
    expires = view.expires ?? '';
    caution = view.caution ?? null;
    outcome = google ? 'pending' : view.state === 'pending' ? 'error' : view.state;
    loading = false;
  }

  async function connect() {
    if (!google || busy) return;
    busy = 'connect';
    const result = await answerGoogleLink(token, 'connect', csrf);
    adopt(result);
    const address = result.state === 'redirect' ? webAddress(result.redirect) : null;
    if (address) {
      // The link is spent and this session bound to it, so the button stays
      // busy until the browser has left.
      leaving = true;
      navigate(address);
      return;
    }
    busy = null;
    answered = true;
    outcome = result.state === 'redirect' ? 'error' : result.state;
  }

  async function cancel() {
    if (!google || busy) return;
    busy = 'cancel';
    const result = await answerGoogleLink(token, 'cancel', csrf);
    busy = null;
    adopt(result);
    answered = true;
    outcome = result.state;
  }

  onMount(() => {
    void load();
  });

  const shown = $derived(outcome && outcome !== 'pending' ? notice(outcome) : null);
  const heading = $derived(shown ? shown.heading : t('page.google.heading', 'Connect Google'));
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
        <div class="notice-actions control-row">
          <Button variant="primary" size="md" onclick={load}>{shown.reload}</Button>
        </div>
      {/if}
    {:else if google}
      <dl class="kv link-summary">
        <dt>{t('page.google.account', 'Account')}</dt>
        <dd>{google.account}</dd>
        {#each google.services as service (service.label)}
          <dt>{service.label}</dt>
          <dd>{service.level}</dd>
        {/each}
        <dt>{t('page.google.expires', 'Link expires')}</dt>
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
          'page.google.help',
          'Google asks you to sign in and approve this access. The Google account you approve is connected to {account} in {bot_name}.',
          { account: google.account, bot_name: botName },
        )}
      </p>
      <div class="link-actions control-row">
        <Button
          variant="primary"
          size="md"
          icon={ExternalLink}
          loading={busy === 'connect'}
          loadingLabel={leaving
            ? t('page.google.opening', 'Opening Google…')
            : t('page.google.continuing', 'Continuing…')}
          disabled={busy === 'cancel'}
          onclick={connect}>{t('page.google.continue', 'Continue to Google')}</Button
        >
        <Button
          variant="secondary"
          size="md"
          onclick={cancel}
          loading={busy === 'cancel'}
          loadingLabel={t('page.google.cancelling', 'Cancelling…')}
          disabled={busy === 'connect'}>{t('page.google.cancel_link', 'Cancel this link')}</Button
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
  .notice-actions,
  .link-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }
  /* The thumb height of the other link pages' buttons, at one weight per row. */
  .notice-actions :global(button),
  .link-actions :global(button) {
    flex: 1 1 10rem;
    min-height: var(--touch-comfort);
  }
  .link-summary {
    margin: 0;
  }
</style>
