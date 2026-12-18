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
   */
  import { onMount } from 'svelte';
  import { ExternalLink } from '@lucide/svelte';
  import { Alert, Button, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import { answerGoogleLink, getGoogleLink, type GoogleLink } from '$lib/publicApi';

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

  function notice(state: string): Notice {
    switch (state) {
      case 'cancelled':
        return {
          heading: 'Link cancelled',
          variant: 'info',
          body: 'Nothing was connected. You can close this page.',
        };
      case 'unavailable':
        return {
          heading: 'Google isn’t set up here',
          variant: 'warn',
          body: `Ask whoever runs ${botName} to set up Google Workspace. This link still works until it expires.`,
        };
      case 'no_services':
        return {
          heading: 'Choose Google services first',
          variant: 'warn',
          body: 'No Google services are selected for this account. Choose them in Settings, Connections, then open this link again.',
        };
      case 'google_unreachable':
        return {
          heading: 'Google couldn’t be reached',
          variant: 'danger',
          body: 'Nothing was connected. Try this link again in a minute.',
          reload: 'Open the link again',
        };
      case 'dead':
        return {
          heading: 'This link has expired or was already used',
          variant: 'warn',
          body: `Ask ${botName} for a new one.`,
        };
      case 'other_account':
        return {
          heading: 'This link belongs to another account',
          variant: 'warn',
          body: 'Sign out first, or open the link where you are not signed in.',
        };
      case 'expired':
        return {
          heading: 'This form expired',
          variant: 'warn',
          body: 'Nothing was connected. Open the link again and try again.',
          reload: 'Open the link again',
        };
      case 'forbidden':
      case 'invalid_request':
        return {
          heading: 'This form was interrupted',
          variant: 'warn',
          body: 'Nothing was connected. Open the link again and try again.',
          reload: 'Open the link again',
        };
      case 'unreachable':
        return {
          heading: `Couldn’t reach ${botName}`,
          variant: 'danger',
          body: answered
            ? 'The link may already be used. Open it again to see whether it still works.'
            : 'Check the connection and try again.',
          reload: answered ? 'Open the link again' : 'Try again',
        };
      default:
        return {
          heading: 'Something went wrong',
          variant: 'danger',
          body: answered
            ? 'Nothing was connected. Open the link again and try again.'
            : 'Try again in a moment.',
          reload: answered ? 'Open the link again' : 'Try again',
        };
    }
  }

  async function load() {
    loading = true;
    answered = false;
    const view = await getGoogleLink(token);
    botName = view.bot_name ?? botName;
    mark = view.mark ?? null;
    csrf = view.csrf ?? '';
    google = view.state === 'pending' && view.google ? view.google : null;
    expires = view.expires ?? '';
    caution = view.caution ?? null;
    outcome = google ? 'pending' : view.state === 'pending' ? 'error' : view.state;
    loading = false;
  }

  /** Google's consent address, or null for anything but a web address (a `javascript:` one). */
  function consentAddress(redirect: string | undefined): string | null {
    if (!redirect) return null;
    try {
      const address = new URL(redirect, window.location.href);
      return address.protocol === 'https:' || address.protocol === 'http:' ? address.href : null;
    } catch {
      return null;
    }
  }

  async function connect() {
    if (!google || busy) return;
    busy = 'connect';
    const result = await answerGoogleLink(token, 'connect', csrf);
    const address = result.state === 'redirect' ? consentAddress(result.redirect) : null;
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
    answered = true;
    outcome = result.state;
  }

  onMount(() => {
    void load();
  });

  const shown = $derived(outcome && outcome !== 'pending' ? notice(outcome) : null);
  const heading = $derived(shown ? shown.heading : 'Connect Google');
</script>

{#if loading}
  <PageLoading />
{:else}
  <PublicPage {botName} {mark} title={heading}>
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
        <dt>Account</dt>
        <dd>{google.account}</dd>
        {#each google.services as service (service.label)}
          <dt>{service.label}</dt>
          <dd>{service.level}</dd>
        {/each}
        <dt>Link expires</dt>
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
        Google asks you to sign in and approve this access. The Google account you approve is
        connected to {google.account} in {botName}.
      </p>
      <div class="link-actions control-row">
        <Button
          variant="primary"
          size="md"
          icon={ExternalLink}
          loading={busy === 'connect'}
          loadingLabel={leaving ? 'Opening Google…' : 'Continuing…'}
          disabled={busy === 'cancel'}
          onclick={connect}>Continue to Google</Button
        >
        <Button
          variant="secondary"
          size="md"
          onclick={cancel}
          loading={busy === 'cancel'}
          loadingLabel="Cancelling…"
          disabled={busy === 'connect'}>Cancel this link</Button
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
