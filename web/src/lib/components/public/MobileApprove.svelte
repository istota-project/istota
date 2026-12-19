<script lang="ts">
  /**
   * The iOS app's approval (`routes/(public)/auth/mobile/authorize/[request]`).
   * The app opens this address in its sign-in sheet; the server has already
   * sent a reader with no session to sign in, so the page is for a signed-in
   * user. It asks the server whom the sign-in would connect, and on Connect
   * goes to the app's fixed callback the server answers with, which the sheet
   * catches. Nothing else a response carries is followed.
   *
   * Every refusal is a fixed sentence: a request that cannot go ahead is
   * started again in the app, and closing the sheet is how to cancel.
   */
  import { onMount } from 'svelte';
  import { Alert, Button, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import {
    appCallback,
    approveMobile,
    getMobileApproval,
    getPublicContext,
    type MobileApproval,
  } from '$lib/publicApi';

  interface Props {
    /** How to leave for the app. Injected only so a test can see the address. */
    navigate?: (url: string) => void;
  }

  let {
    navigate = (url: string) => {
      window.location.assign(url);
    },
  }: Props = $props();

  type Action = 'reload' | 'sign_in' | null;

  interface Notice {
    heading: string;
    variant: 'warn' | 'danger';
    body: string;
    action: Action;
  }

  /** The request this address names: its last segment, which the server checked before serving the page. */
  const request = decodeURIComponent(window.location.pathname.split('/').pop() ?? '');
  const here = window.location.pathname;

  let loading = $state(true);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let sheet = $state(false);
  let csrf = $state('');
  let approval = $state<MobileApproval>({});
  let busy = $state(false);
  let handedOff = $state(false);
  let outcome = $state('');

  function notice(state: string): Notice {
    switch (state) {
      case 'signed_out':
        return {
          heading: 'Sign in to continue',
          variant: 'warn',
          body: 'Your session has ended. Sign in again to connect the app.',
          action: 'sign_in',
        };
      case 'dead':
        return {
          heading: 'This sign-in can’t continue',
          variant: 'warn',
          body: 'Start signing in again from the Istota app.',
          action: null,
        };
      case 'used':
        return {
          heading: 'This sign-in was already approved',
          variant: 'warn',
          body: 'Return to the Istota app. If it didn’t sign in, start again there.',
          action: null,
        };
      case 'lapsed':
        return {
          heading: 'This sign-in has expired',
          variant: 'warn',
          body: 'A sign-in from the app lasts ten minutes. Start again from the Istota app.',
          action: null,
        };
      case 'throttled':
        return {
          heading: 'Too many attempts',
          variant: 'warn',
          body: 'Wait a few minutes, then start again from the Istota app.',
          action: null,
        };
      case 'expired':
        return {
          heading: 'This form expired',
          variant: 'warn',
          body: 'Reload this page and approve again.',
          action: 'reload',
        };
      case 'forbidden':
      case 'invalid_request':
        return {
          heading: 'This form was interrupted',
          variant: 'warn',
          body: 'Reload this page and approve again.',
          action: 'reload',
        };
      case 'unavailable':
        return {
          heading: 'Sign-in is unavailable',
          variant: 'danger',
          body: 'Try again in a moment.',
          action: 'reload',
        };
      case 'unreachable':
        return {
          heading: `Couldn’t reach ${botName}`,
          variant: 'danger',
          body: 'Check the connection and try again.',
          action: 'reload',
        };
      default:
        return {
          heading: 'Something went wrong',
          variant: 'danger',
          body: 'Try again in a moment.',
          action: 'reload',
        };
    }
  }

  async function connect() {
    if (busy) return;
    busy = true;
    const result = await approveMobile(request, csrf);
    const address = result.state === 'redirect' ? appCallback(result.redirect, request) : null;
    busy = false;
    if (address) {
      handedOff = true;
      navigate(address);
      return;
    }
    outcome = result.state === 'redirect' ? 'error' : result.state;
  }

  onMount(() => {
    void (async () => {
      // One after the other: each answer re-sends the whole session cookie, so a
      // view answering last would drop the token the context just minted.
      const context = await getPublicContext('mobile-approve');
      const view = await getMobileApproval(request);
      botName = context.bot_name ?? view.bot_name ?? botName;
      mark = context.mark ?? null;
      sheet = context.sheet === true;
      csrf = context.csrf ?? '';
      approval = view;
      if (context.state !== 'ok') outcome = context.state;
      else if (view.state !== 'pending' || !view.account || !view.installation) {
        outcome = view.state === 'pending' ? 'error' : view.state;
      }
      loading = false;
    })();
  });

  const shown = $derived(outcome ? notice(outcome) : null);
</script>

{#if loading}
  <PageLoading label="Loading…" />
{:else}
  <PublicPage
    {botName}
    {mark}
    {sheet}
    title={shown
      ? shown.heading
      : handedOff
        ? 'Return to the Istota app'
        : 'Connect the Istota app'}
  >
    {#if shown}
      <Alert variant={shown.variant} role="alert">
        {#snippet children()}
          <p class="approve-text">{shown.body}</p>
        {/snippet}
      </Alert>
      {#if shown.action}
        <div class="approve-actions control-row">
          <Button variant="primary" size="md" href={here} reload>
            {shown.action === 'sign_in' ? 'Sign in' : 'Reload'}
          </Button>
        </div>
      {/if}
    {:else if handedOff}
      <p class="approve-text">The app is finishing signing in.</p>
    {:else if approval.account}
      <p class="approve-text">
        Connect the Istota app as <strong>{approval.account.display_name}</strong>
        ({approval.account.username}) on
        <span class="approve-installation">{approval.installation}</span>?
      </p>
      <div class="approve-actions control-row">
        <Button variant="primary" size="md" loading={busy} onclick={connect}>Connect app</Button>
      </div>
      <p class="approve-text caption">
        Approve only if you started this sign-in in the app. To cancel, close this sign-in window.
      </p>
    {/if}
  </PublicPage>
{/if}

<style>
  .approve-text {
    margin: 0;
  }
  .approve-installation {
    overflow-wrap: anywhere;
  }
  .approve-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }
  .approve-actions :global(a),
  .approve-actions :global(button) {
    flex: 1 1 10rem;
    min-height: var(--touch-comfort);
  }
</style>
