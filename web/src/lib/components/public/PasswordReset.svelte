<script lang="ts">
  /**
   * Asking for a password reset link (`routes/(public)/auth/reset`), also where
   * the Security card sends a user who has no password yet. A request that
   * reached the server always answers the same, so the page never says whether
   * the address can sign in; the link arrives by mail and opens the
   * set-password page.
   */
  import { onMount } from 'svelte';
  import { Alert, Button, Field, FormStack, Input, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import { getPublicContext, requestPasswordReset, signInAddress } from '$lib/publicApi';

  let loading = $state(true);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let sheet = $state(false);
  let signInHref = $state(signInAddress(null));
  let csrf = $state('');
  let email = $state('');
  let busy = $state(false);
  let outcome = $state('');

  async function load() {
    loading = true;
    const context = await getPublicContext('reset');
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
    const result = await requestPasswordReset(email, csrf);
    busy = false;
    outcome = result.state;
  }

  onMount(() => {
    void load();
  });

  const refusal = $derived.by(() => {
    switch (outcome) {
      case '':
      case 'sent':
        return '';
      case 'expired':
        return 'This form expired. Reload it and try again.';
      case 'forbidden':
      case 'invalid_request':
        return 'This form was interrupted. Reload it and try again.';
      case 'method_off':
        return `Email sign-in is turned off here. Ask whoever runs ${botName} how to sign in.`;
      case 'unreachable':
        return `Couldn’t reach ${botName}. Check the connection and try again.`;
      default:
        return 'Something went wrong. Try again in a moment.';
    }
  });
</script>

{#if loading}
  <PageLoading />
{:else}
  <PublicPage
    {botName}
    {mark}
    {sheet}
    title={outcome === 'sent' ? 'Check your email' : 'Reset your password'}
  >
    {#if outcome === 'sent'}
      <Alert variant="info" role="status">
        {#snippet children()}
          <p class="notice-body">
            If this address can sign in, an email with a link will arrive shortly.
          </p>
        {/snippet}
      </Alert>
      <div class="reset-actions control-row">
        <Button variant="primary" size="md" href={signInHref} reload>Back to sign in</Button>
      </div>
    {:else}
      {#if refusal}
        <Alert variant="danger" role="alert">
          {#snippet children()}
            <p class="notice-body">{refusal}</p>
          {/snippet}
        </Alert>
        <div class="reset-actions control-row">
          <Button variant="secondary" size="md" onclick={load}>Reload the form</Button>
        </div>
      {/if}
      <FormStack as="form" onsubmit={submit}>
        <Field label="Email" required>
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
        <div class="reset-actions control-row">
          <Button type="submit" variant="primary" size="md" loading={busy}
            >Send password reset link</Button
          >
        </div>
        <a class="caption" href={signInHref} data-sveltekit-reload>Back to sign in</a>
      </FormStack>
    {/if}
  </PublicPage>
{/if}

<style>
  .notice-body {
    margin: 0;
  }
  .reset-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }
  .reset-actions :global(a),
  .reset-actions :global(button) {
    flex: 1 1 10rem;
    min-height: var(--touch-comfort);
  }
</style>
