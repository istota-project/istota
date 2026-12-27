<script lang="ts">
  /**
   * Where an OAuth callback sends a failure (`webui/app.py`'s
   * `_public_error_redirect`): a fixed code in `reason`, which this page turns
   * into fixed words. Nothing the provider or the server said crosses, and a
   * code the page does not know gets the general sentence. The context call
   * brings the bot's name and mark, and `sheet` when a Nextcloud sign-in
   * started in the iOS app's sheet failed.
   */
  import { onMount } from 'svelte';
  import { page } from '$app/state';
  import { Alert, Button, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import { getPublicContext, signInAddress } from '$lib/publicApi';

  type Variant = 'info' | 'warn' | 'danger';

  interface Wording {
    heading: string;
    variant: Variant;
    body: string;
    /** A failed sign-in offers another try, as the server's card did. */
    retry?: boolean;
  }

  const reason = page.url.searchParams.get('reason') ?? '';

  let loading = $state(true);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let sheet = $state(false);
  let signInHref = $state(signInAddress(null));

  function wording(code: string): Wording {
    switch (code) {
      case 'google_not_connected':
        return {
          heading: 'Google wasn’t connected',
          variant: 'danger',
          body: `Nothing was stored. Ask ${botName} for a new link to try again.`,
        };
      case 'google_unavailable':
        return {
          heading: 'Google isn’t set up here',
          variant: 'warn',
          body: `Nothing was stored. Ask whoever runs ${botName} to set up Google Workspace.`,
        };
      case 'sign_in_expired':
        return {
          heading: 'Sign-in could not be completed',
          variant: 'danger',
          body:
            'This sign-in link has expired, or your browser did not send the cookie ' +
            'that started it. Please sign in again.',
          retry: true,
        };
      case 'sign_in_declined':
        return {
          heading: 'Sign-in was declined',
          variant: 'danger',
          body: 'The identity provider did not authorise this sign-in.',
          retry: true,
        };
      case 'sign_in_unavailable':
        return {
          heading: 'Sign-in is temporarily unavailable',
          variant: 'warn',
          body: 'Could not reach the identity provider. Please try again shortly.',
          retry: true,
        };
      case 'identity_unverified':
        return {
          heading: 'Identity verification failed',
          variant: 'warn',
          body: 'The identity provider did not confirm who signed in. Please try again shortly.',
          retry: true,
        };
      case 'user_not_configured':
        return {
          heading: 'Access denied',
          variant: 'danger',
          body: `This user is not configured. Ask whoever runs ${botName} to add you.`,
          retry: true,
        };
      case 'sign_in_failed':
        return {
          heading: 'Sign-in failed',
          variant: 'danger',
          body: 'Sign-in could not be completed.',
          retry: true,
        };
      default:
        return {
          heading: 'Something went wrong',
          variant: 'danger',
          body: 'Nothing was changed. Go back to where you started and try again.',
        };
    }
  }

  onMount(async () => {
    const context = await getPublicContext();
    botName = context.bot_name ?? botName;
    mark = context.mark ?? null;
    sheet = context.sheet === true;
    signInHref = signInAddress(context.next);
    loading = false;
  });

  const shown = $derived(wording(reason));
</script>

{#if loading}
  <PageLoading />
{:else}
  <PublicPage {botName} {mark} {sheet} title={shown.heading}>
    <Alert variant={shown.variant} role="note">
      {#snippet children()}
        <p class="notice-body">{shown.body}</p>
      {/snippet}
    </Alert>
    {#if shown.retry}
      <div class="control-row">
        <Button variant="primary" size="md" href={signInHref} reload>Try signing in again</Button>
      </div>
    {/if}
  </PublicPage>
{/if}

<style>
  .notice-body {
    margin: 0;
  }
</style>
