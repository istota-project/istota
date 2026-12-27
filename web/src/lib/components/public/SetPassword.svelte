<script lang="ts">
  /**
   * Setting a password from an emailed enrol or reset link
   * (`routes/(public)/auth/set-password`). The link's address is mailed and
   * printed, so it never moves: the web server answers
   * `/istota/auth/set-password?token=` with this document whatever the token.
   *
   * The page asks the context for its CSRF token and the link's view whether
   * the token is live, in one go; neither writes anything, since a mail
   * client's preview fetches the address. A set password answers the server's
   * landing, which the page navigates to. A mismatch or a password the policy
   * refuses leaves the link live and says so beside the field, in the
   * policy's own words for the second; every dead link reads the same.
   */
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import { Alert, Button, Field, FormStack, Input, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import {
    getPublicContext,
    getSetPasswordLink,
    setPassword,
    signInAddress,
    webAddress,
  } from '$lib/publicApi';

  interface Props {
    token: string;
    /** How to leave once signed in. Injected only so a test can see the address. */
    navigate?: (url: string) => void;
  }

  let {
    token,
    navigate = (url: string) => {
      window.location.assign(url);
    },
  }: Props = $props();

  type Variant = 'warn' | 'danger';
  interface Notice {
    heading: string;
    variant: Variant;
    body: string;
    /** Where the way on goes: a new link, the sign-in page, or this form again. */
    next: 'reset' | 'login' | 'reload';
  }

  let loading = $state(true);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let sheet = $state(false);
  let signInHref = $state(signInAddress(null));
  let csrf = $state('');
  let purpose = $state<'enrol' | 'reset'>('enrol');
  let password = $state('');
  let confirmPassword = $state('');
  let busy = $state(false);
  let leaving = $state(false);
  let mismatch = $state(false);
  let weak = $state('');
  let outcome = $state('');

  function notice(state: string): Notice {
    switch (state) {
      case 'dead':
        return {
          heading: 'This link is invalid',
          variant: 'warn',
          body: 'It may have expired or already been used. Request a new link.',
          next: 'reset',
        };
      case 'method_off':
        return {
          heading: 'Email sign-in is off',
          variant: 'warn',
          body: `Ask whoever runs ${botName} how to sign in.`,
          next: 'login',
        };
      case 'expired':
        return {
          heading: 'This form expired',
          variant: 'warn',
          body: 'Reload it and enter the password again.',
          next: 'reload',
        };
      case 'forbidden':
      case 'invalid_request':
        return {
          heading: 'This form was interrupted',
          variant: 'warn',
          body: 'Reload it and enter the password again.',
          next: 'reload',
        };
      case 'unreachable':
        return {
          heading: `Couldn’t reach ${botName}`,
          variant: 'danger',
          body: 'Check the connection and try again.',
          next: 'reload',
        };
      default:
        return {
          heading: 'Something went wrong',
          variant: 'danger',
          body: 'Try again in a moment.',
          next: 'reload',
        };
    }
  }

  async function load() {
    loading = true;
    outcome = '';
    mismatch = false;
    weak = '';
    if (!token) {
      outcome = 'dead';
      loading = false;
      return;
    }
    // One after the other: each answer re-sends the whole session cookie, so a
    // link view answering last would drop the token the context just minted.
    const context = await getPublicContext('set-password');
    const link = await getSetPasswordLink(token);
    botName = context.bot_name ?? link.bot_name ?? botName;
    mark = context.mark ?? null;
    sheet = context.sheet === true;
    signInHref = signInAddress(context.next);
    csrf = context.csrf ?? '';
    if (context.state !== 'ok') {
      outcome = context.state;
    } else if (link.state === 'pending' && link.purpose) {
      purpose = link.purpose;
    } else {
      outcome = link.state === 'pending' ? 'error' : link.state;
    }
    loading = false;
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (busy) return;
    busy = true;
    mismatch = false;
    weak = '';
    const result = await setPassword(token, password, confirmPassword, csrf);
    const address = result.state === 'redirect' ? webAddress(result.redirect) : null;
    if (address) {
      leaving = true;
      navigate(address);
      return;
    }
    busy = false;
    password = '';
    confirmPassword = '';
    if (result.state === 'mismatch') {
      mismatch = true;
      return;
    }
    if (result.state === 'weak') {
      weak = result.message || 'This password is not allowed. Choose another.';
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
    title={shown
      ? shown.heading
      : purpose === 'reset'
        ? 'Reset your password'
        : 'Set your password'}
  >
    {#if shown}
      <Alert variant={shown.variant} role="alert">
        {#snippet children()}
          <p class="notice-body">{shown.body}</p>
        {/snippet}
      </Alert>
      <div class="password-actions control-row">
        {#if shown.next === 'reset'}
          <Button variant="primary" size="md" href="{base}/auth/reset" reload
            >Request a new link</Button
          >
        {:else if shown.next === 'login'}
          <Button variant="primary" size="md" href={signInHref} reload>Back to sign in</Button>
        {:else}
          <Button variant="primary" size="md" onclick={load}>Reload the form</Button>
        {/if}
      </div>
    {:else}
      <FormStack as="form" onsubmit={submit}>
        <Field label="New password" error={weak || undefined} required>
          <Input
            type="password"
            revealable
            bind:value={password}
            name="password"
            autocomplete="new-password"
            autocapitalize="off"
            spellcheck={false}
            invalid={!!weak}
            required
          />
        </Field>
        <Field
          label="Confirm password"
          error={mismatch ? 'Passwords must match.' : undefined}
          required
        >
          <Input
            type="password"
            revealable
            bind:value={confirmPassword}
            name="confirm_password"
            autocomplete="new-password"
            autocapitalize="off"
            spellcheck={false}
            invalid={mismatch}
            required
          />
        </Field>
        <div class="password-actions control-row">
          <Button type="submit" variant="primary" size="md" loading={busy || leaving}
            >Set password and sign in</Button
          >
        </div>
      </FormStack>
    {/if}
  </PublicPage>
{/if}

<style>
  .notice-body {
    margin: 0;
  }
  .password-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }
  .password-actions :global(a),
  .password-actions :global(button) {
    flex: 1 1 10rem;
    min-height: var(--touch-comfort);
  }
</style>
