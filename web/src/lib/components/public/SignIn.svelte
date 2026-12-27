<script lang="ts">
  /**
   * The sign-in page (`routes/(public)/login`), served at `/istota/login`.
   *
   * The context names the methods `[web] auth` enables, whether the page is in
   * the iOS app's sign-in sheet, and hands out the password form's and the
   * code request's CSRF tokens. Nextcloud is a full navigation to the server's
   * `/login?go=1`, carrying the `next` key the server recorded, since the
   * provider hop starts the marker over. The pages that link back here carry it
   * too (`signInAddress`). Email offers a password or an emailed
   * code; both fields share one address, so switching keeps what was typed.
   * `?email=` (first-run setup's last screen) fills it.
   *
   * A password sign-in answers the server's landing, which the page navigates
   * to, or `code_required`, which moves to the code page; a code request moves to the code page. Every other answer is a fixed
   * sentence here, and a password refusal is one sentence whatever the reason.
   */
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import { page } from '$app/state';
  import { Cloud, Mail } from '@lucide/svelte';
  import { Alert, Button, Field, FormStack, Input, PageLoading, ToggleGroup } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import {
    getPublicContext,
    requestSignInCode,
    signInWithPassword,
    webAddress,
    type SignInMethod,
  } from '$lib/publicApi';

  interface Props {
    /** How to leave once signed in. Injected only so a test can see the address. */
    navigate?: (url: string) => void;
  }

  let {
    navigate = (url: string) => {
      window.location.assign(url);
    },
  }: Props = $props();

  // An address longer than this is no address, as the server reads it too.
  const MAX_EMAIL = 320;

  let loading = $state(true);
  let unreachable = $state(false);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let sheet = $state(false);
  let methods = $state<SignInMethod[]>([]);
  let csrf = $state('');
  let codeCsrf = $state('');
  let nextKey = $state<string | null>(null);

  const handed = page.url.searchParams.get('email') ?? '';
  let email = $state(handed.length <= MAX_EMAIL ? handed : '');
  let password = $state('');
  let mode = $state<string>('password');
  let busy = $state(false);
  let leaving = $state(false);
  /** The fixed sentence for the last refusal, shown above the form. */
  let refusal = $state<{ text: string; reload: boolean } | null>(null);

  const nextcloudHref = $derived(
    `${base}/login?go=1${nextKey ? `&next=${encodeURIComponent(nextKey)}` : ''}`,
  );
  const hasEmail = $derived(methods.includes('email'));
  const hasNextcloud = $derived(methods.includes('nextcloud'));
  const onlyLocal = $derived(methods.includes('local_code') && !hasEmail && !hasNextcloud);

  async function load() {
    loading = true;
    refusal = null;
    const context = await getPublicContext('login');
    botName = context.bot_name ?? botName;
    mark = context.mark ?? null;
    unreachable = context.state !== 'ok';
    sheet = context.sheet === true;
    methods = context.methods ?? [];
    csrf = context.csrf ?? '';
    codeCsrf = context.code_csrf ?? '';
    nextKey = context.next ?? null;
    loading = false;
  }

  function refusalFor(state: string): { text: string; reload: boolean } {
    switch (state) {
      case 'failed':
        return { text: 'Email or password was not accepted.', reload: false };
      case 'invalid_email':
        return { text: 'Enter a valid email address.', reload: false };
      case 'throttled':
        return { text: 'Too many attempts. Wait a few minutes and try again.', reload: false };
      case 'unavailable':
        return { text: 'Sign-in is unavailable. Try again in a moment.', reload: false };
      case 'method_off':
        return { text: 'Email sign-in is turned off here.', reload: false };
      case 'expired':
        return { text: 'This form expired. Reload it and try again.', reload: true };
      case 'forbidden':
      case 'invalid_request':
        return { text: 'This form was interrupted. Reload it and try again.', reload: true };
      case 'unreachable':
        return {
          text: `Couldn’t reach ${botName}. Check the connection and try again.`,
          reload: false,
        };
      default:
        return { text: 'Something went wrong. Try again in a moment.', reload: false };
    }
  }

  async function submitPassword(event: SubmitEvent) {
    event.preventDefault();
    if (busy) return;
    busy = true;
    refusal = null;
    const result = await signInWithPassword(email, password, csrf);
    const address =
      result.state === 'code_required'
        ? `${base}/auth/sign-in-code`
        : result.state === 'redirect'
          ? webAddress(result.redirect)
          : null;
    if (address) {
      leaving = true;
      navigate(address);
      return;
    }
    busy = false;
    password = '';
    refusal = refusalFor(result.state === 'redirect' ? 'error' : result.state);
  }

  async function submitCode(event: SubmitEvent) {
    event.preventDefault();
    if (busy) return;
    busy = true;
    refusal = null;
    const result = await requestSignInCode(email, codeCsrf);
    if (result.state === 'sent') {
      leaving = true;
      navigate(`${base}/auth/sign-in-code`);
      return;
    }
    busy = false;
    refusal = refusalFor(result.state);
  }

  function switchMode(value: string | string[]) {
    mode = typeof value === 'string' ? value : mode;
    refusal = null;
  }

  onMount(() => {
    void load();
  });
</script>

{#if loading}
  <PageLoading />
{:else}
  <PublicPage {botName} {mark} {sheet} title="Sign in to continue">
    {#if unreachable}
      <Alert variant="danger" role="alert">
        {#snippet children()}
          <p class="notice-body">
            Couldn’t reach {botName}. Check the connection and try again.
          </p>
        {/snippet}
      </Alert>
      <div class="sign-in-actions control-row">
        <Button variant="primary" size="md" onclick={load}>Try again</Button>
      </div>
    {:else}
      {#if refusal}
        <Alert variant="danger" role="alert">
          {#snippet children()}
            <p class="notice-body">{refusal?.text}</p>
          {/snippet}
        </Alert>
        {#if refusal.reload}
          <div class="sign-in-actions control-row">
            <Button variant="secondary" size="md" onclick={load}>Reload the form</Button>
          </div>
        {/if}
      {/if}

      {#if hasNextcloud}
        <div class="sign-in-actions control-row nextcloud">
          <Button variant="pill" size="md" icon={Cloud} href={nextcloudHref} reload
            >Log in with Nextcloud</Button
          >
        </div>
      {/if}

      {#if hasEmail}
        {#if hasNextcloud}
          <p class="divider micro-label" aria-hidden="true">or</p>
        {/if}
        <ToggleGroup
          label="Sign in with email"
          variant="tabs"
          options={[
            { value: 'password', label: 'Password' },
            { value: 'code', label: 'Email code' },
          ]}
          value={mode}
          onValueChange={switchMode}
        />

        {#if mode === 'password'}
          <FormStack as="form" onsubmit={submitPassword}>
            <Field label="Email" required>
              <Input
                type="email"
                bind:value={email}
                name="email"
                autocomplete="username"
                autocapitalize="off"
                spellcheck={false}
                required
              />
            </Field>
            <Field label="Password" required>
              {#snippet description()}
                <a class="recovery" href="{base}/auth/reset" data-sveltekit-reload
                  >Forgot password?</a
                >
              {/snippet}
              <Input
                type="password"
                revealable
                bind:value={password}
                name="password"
                autocomplete="current-password"
                required
              />
            </Field>
            <div class="sign-in-actions control-row">
              <Button type="submit" variant="primary" size="md" loading={busy || leaving}
                >Log in</Button
              >
            </div>
          </FormStack>
        {:else}
          <FormStack as="form" onsubmit={submitCode}>
            <Field
              label="Email"
              description="We’ll email you a 6-digit sign-in code. No password needed."
              required
            >
              <Input
                type="email"
                bind:value={email}
                name="email"
                autocomplete="email"
                autocapitalize="off"
                spellcheck={false}
                required
              />
            </Field>
            <div class="sign-in-actions control-row">
              <Button
                type="submit"
                variant="primary"
                size="md"
                icon={Mail}
                loading={busy || leaving}>Email me a code</Button
              >
            </div>
          </FormStack>
        {/if}
      {/if}

      {#if onlyLocal}
        <p class="notice-body">Open Istota from the app on this Mac to sign in.</p>
      {/if}
    {/if}

    {#snippet footer()}
      Running <a href="https://istota.cynium.com" target="_blank" rel="noopener">Istota</a>
    {/snippet}
  </PublicPage>
{/if}

<style>
  .notice-body {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .sign-in-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }
  /* The thumb height of the other signed-out pages' buttons. */
  .sign-in-actions :global(a),
  .sign-in-actions :global(button) {
    flex: 1 1 10rem;
    min-height: var(--touch-comfort);
  }
  /* A rule either side of the word, the way the card drew it before it was a
     web app route. */
  .divider {
    display: flex;
    align-items: center;
    gap: var(--space-3);
    margin: var(--space-2) 0;
  }
  .divider::before,
  .divider::after {
    content: '';
    flex: 1;
    height: 1px;
    background: var(--border-default);
  }
  /* Nextcloud's blue on its cloud, as the card has always drawn it. */
  .nextcloud :global(svg) {
    color: var(--accent-blue);
  }
  /* Shrink-wrapped and pushed right, so only the words take the tap. */
  .recovery {
    display: table;
    margin-left: auto;
    color: var(--text-muted);
    text-decoration: none;
  }
  .recovery:hover {
    color: var(--text-primary);
    text-decoration: underline;
  }
</style>
