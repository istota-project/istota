<script lang="ts">
  /**
   * The Mac app's sign-in (`routes/(public)/auth/local`). The app mints a
   * one-use code inside its VM and opens `/istota/auth/local#<code>`: the
   * fragment never reaches a server log, and the page drops it from the
   * history before it posts it.
   *
   * With a code, the page shows only the loader until the server's landing
   * loads, so the app's window goes from its own "Signing in…" to the web UI
   * without a card in between. Without one, it offers a field to type a code
   * into. A refused code is one sentence whatever the reason, since the way on
   * is the same: open the app again.
   */
  import { onMount } from 'svelte';
  import { replaceState } from '$app/navigation';
  import { page } from '$app/state';
  import { Alert, Button, Field, FormStack, Input, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import { getPublicContext, signInAddress, signInWithLocalCode, webAddress } from '$lib/publicApi';

  interface Props {
    /** How to leave once signed in. Injected only so a test can see the address. */
    navigate?: (url: string) => void;
  }

  let {
    navigate = (url: string) => {
      window.location.assign(url);
    },
  }: Props = $props();

  interface Notice {
    heading: string;
    variant: 'warn' | 'danger';
    body: string;
  }

  let loading = $state(true);
  let handingOff = $state(false);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let sheet = $state(false);
  let signInHref = $state(signInAddress(null));
  let csrf = $state('');
  let code = $state('');
  let busy = $state(false);
  let outcome = $state('');

  function notice(state: string): Notice {
    switch (state) {
      case 'dead':
        return {
          heading: 'This login code has expired',
          variant: 'warn',
          body: 'A login code works once, for a minute. Open Istota from the app again.',
        };
      case 'expired':
        return {
          heading: 'This form expired',
          variant: 'warn',
          body: 'Open Istota from the app again.',
        };
      case 'forbidden':
      case 'invalid_request':
        return {
          heading: 'This form was interrupted',
          variant: 'warn',
          body: 'Open Istota from the app again.',
        };
      case 'method_off':
        return {
          heading: 'Login codes are off',
          variant: 'warn',
          body: `Ask whoever runs ${botName} how to sign in.`,
        };
      case 'unavailable':
        return {
          heading: 'Sign-in is unavailable',
          variant: 'danger',
          body: 'Try again in a moment.',
        };
      case 'unreachable':
        return {
          heading: `Couldn’t reach ${botName}`,
          variant: 'danger',
          body: 'Check the connection and try again.',
        };
      default:
        return {
          heading: 'Something went wrong',
          variant: 'danger',
          body: 'Try again in a moment.',
        };
    }
  }

  /** The code from the fragment, cleared from the address before anything else happens. */
  function takeFragmentCode(): string {
    const hash = location.hash.replace(/^#/, '');
    if (!hash) return '';
    const url = location.pathname + location.search;
    try {
      replaceState(url, page.state);
    } catch {
      // Kit refuses a shallow write before its router has started; the
      // browser's own is the same write without the bookkeeping.
      history.replaceState(history.state, '', url);
    }
    try {
      return decodeURIComponent(hash).trim();
    } catch {
      return hash.trim();
    }
  }

  async function signIn(value: string) {
    const result = await signInWithLocalCode(value, csrf);
    const address = result.state === 'redirect' ? webAddress(result.redirect) : null;
    if (address) {
      navigate(address);
      return;
    }
    outcome = result.state === 'redirect' ? 'error' : result.state;
    handingOff = false;
    busy = false;
    code = '';
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (busy) return;
    busy = true;
    await signIn(code);
  }

  onMount(() => {
    const fromApp = takeFragmentCode();
    handingOff = fromApp !== '';
    void (async () => {
      const context = await getPublicContext('local');
      botName = context.bot_name ?? botName;
      mark = context.mark ?? null;
      sheet = context.sheet === true;
      signInHref = signInAddress(context.next);
      csrf = context.csrf ?? '';
      loading = false;
      if (context.state !== 'ok') {
        outcome = context.state;
        handingOff = false;
        return;
      }
      if (handingOff) await signIn(fromApp);
    })();
  });

  const shown = $derived(outcome ? notice(outcome) : null);
</script>

{#if loading || handingOff}
  <PageLoading label={handingOff ? 'Signing in…' : 'Loading…'} />
{:else}
  <PublicPage
    {botName}
    {mark}
    {sheet}
    title={shown ? shown.heading : 'Signing in on this Mac'}
    lead={shown ? undefined : 'Enter the login code from the Istota app on this Mac.'}
  >
    {#if shown}
      <Alert variant={shown.variant} role="alert">
        {#snippet children()}
          <p class="notice-body">{shown.body}</p>
        {/snippet}
      </Alert>
      <div class="local-actions control-row">
        <Button variant="primary" size="md" href={signInHref} reload>Back to sign in</Button>
      </div>
    {:else}
      <FormStack as="form" onsubmit={submit}>
        <Field label="Login code" required>
          <Input
            bind:value={code}
            name="code"
            autocomplete="off"
            autocapitalize="off"
            spellcheck={false}
            monospace
            required
          />
        </Field>
        <div class="local-actions control-row">
          <Button type="submit" variant="primary" size="md" loading={busy}>Sign in</Button>
        </div>
      </FormStack>
    {/if}
  </PublicPage>
{/if}

<style>
  .notice-body {
    margin: 0;
  }
  .local-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }
  .local-actions :global(a),
  .local-actions :global(button) {
    flex: 1 1 10rem;
    min-height: var(--touch-comfort);
  }
</style>
