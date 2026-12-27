<script lang="ts">
  /**
   * Where the emailed sign-in code is typed (`routes/(public)/auth/sign-in-code`),
   * in the browser that asked for it: the code redeems only together with a
   * secret this browser's session holds, so the server sends a browser with no
   * request back to the sign-in page before this one loads.
   *
   * A right code answers the server's landing, which the page navigates to. A
   * wrong one leaves the request live and says so beside the field; an expired,
   * used, replaced or too-often-mistyped one ends it, with one sentence for all.
   */
  import { onMount } from 'svelte';
  import { Alert, Button, Field, FormStack, Input, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import { enterSignInCode, getPublicContext, signInAddress, webAddress } from '$lib/publicApi';

  interface Props {
    /** How to leave once signed in. Injected only so a test can see the address. */
    navigate?: (url: string) => void;
  }

  let {
    navigate = (url: string) => {
      window.location.assign(url);
    },
  }: Props = $props();

  type Variant = 'warn' | 'danger';
  interface Notice {
    heading: string;
    variant: Variant;
    body: string;
    /** Whether the way on is the sign-in page rather than this form again. */
    restart: boolean;
  }

  let loading = $state(true);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let sheet = $state(false);
  let signInHref = $state(signInAddress(null));
  let csrf = $state('');
  let code = $state('');
  let busy = $state(false);
  let leaving = $state(false);
  let wrong = $state(false);
  let outcome = $state('');

  function notice(state: string): Notice {
    switch (state) {
      case 'dead':
        return {
          heading: 'This code has expired',
          variant: 'warn',
          body: 'It may have been used, replaced by a newer one, or mistyped too many times. Request a new code.',
          restart: true,
        };
      case 'method_off':
        return {
          heading: 'Email sign-in is off',
          variant: 'warn',
          body: `Ask whoever runs ${botName} how to sign in.`,
          restart: true,
        };
      case 'expired':
        return {
          heading: 'This form expired',
          variant: 'warn',
          body: 'Reload it and enter the code again.',
          restart: false,
        };
      case 'forbidden':
      case 'invalid_request':
        return {
          heading: 'This form was interrupted',
          variant: 'warn',
          body: 'Reload it and enter the code again.',
          restart: false,
        };
      case 'unavailable':
        return {
          heading: 'Sign-in is unavailable',
          variant: 'danger',
          body: 'Try again in a moment.',
          restart: false,
        };
      case 'unreachable':
        return {
          heading: `Couldn’t reach ${botName}`,
          variant: 'danger',
          body: 'Check the connection and try again.',
          restart: false,
        };
      default:
        return {
          heading: 'Something went wrong',
          variant: 'danger',
          body: 'Try again in a moment.',
          restart: false,
        };
    }
  }

  async function load() {
    loading = true;
    outcome = '';
    wrong = false;
    const context = await getPublicContext('sign-in-code');
    botName = context.bot_name ?? botName;
    mark = context.mark ?? null;
    sheet = context.sheet === true;
    signInHref = signInAddress(context.next);
    csrf = context.csrf ?? '';
    outcome = context.state === 'ok' ? '' : context.state;
    loading = false;
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (busy) return;
    busy = true;
    wrong = false;
    const result = await enterSignInCode(code, csrf);
    const address = result.state === 'redirect' ? webAddress(result.redirect) : null;
    if (address) {
      leaving = true;
      navigate(address);
      return;
    }
    busy = false;
    code = '';
    if (result.state === 'bad') {
      wrong = true;
      return;
    }
    outcome = result.state === 'redirect' ? 'error' : result.state;
  }

  onMount(() => {
    void load();
  });

  const shown = $derived(outcome ? notice(outcome) : null);
</script>

{#if loading}
  <PageLoading />
{:else}
  <PublicPage
    {botName}
    {mark}
    {sheet}
    title={shown ? shown.heading : 'Check your email'}
    lead={shown
      ? undefined
      : 'If this address can sign in, a 6-digit code is on its way. Enter it here, in this window.'}
  >
    {#if shown}
      <Alert variant={shown.variant} role="alert">
        {#snippet children()}
          <p class="notice-body">{shown.body}</p>
        {/snippet}
      </Alert>
      <div class="code-actions control-row">
        {#if shown.restart}
          <Button variant="primary" size="md" href={signInHref} reload>Back to sign in</Button>
        {:else}
          <Button variant="primary" size="md" onclick={load}>Reload the form</Button>
        {/if}
      </div>
    {:else}
      <FormStack as="form" onsubmit={submit}>
        <Field
          label="Code"
          error={wrong ? 'That code was not accepted. Check it and try again.' : undefined}
          required
        >
          <Input
            bind:value={code}
            name="code"
            inputmode="numeric"
            autocomplete="one-time-code"
            maxlength={9}
            invalid={wrong}
            required
          />
        </Field>
        <div class="code-actions control-row">
          <Button type="submit" variant="primary" size="md" loading={busy || leaving}
            >Sign in</Button
          >
        </div>
        <a class="caption" href={signInHref} data-sveltekit-reload
          >Use a different address or send a new code</a
        >
      </FormStack>
    {/if}
  </PublicPage>
{/if}

<style>
  .notice-body {
    margin: 0;
  }
  .code-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }
  .code-actions :global(a),
  .code-actions :global(button) {
    flex: 1 1 10rem;
    min-height: var(--touch-comfort);
  }
</style>
