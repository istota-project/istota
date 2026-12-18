<script lang="ts">
  /**
   * A one-use secret link, signed out. The web server answers
   * `/istota/secret?token=` with this document whatever the token: a
   * credential link, a held-mail review link (`draft_review`), a Google
   * connect link (`google_connect`), or a dead one.
   *
   * The token comes from the address. `getSecretLink` says which link it is,
   * and that link's own component reads its view and answers. A link that died
   * between the address and the lookup gets the server's words for it, so a
   * guess learns nothing about what it was.
   */
  import { onMount } from 'svelte';
  import { page } from '$app/state';
  import { Alert, Button, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import CredentialLink from '$lib/components/public/CredentialLink.svelte';
  import DraftReviewLink from '$lib/components/public/DraftReviewLink.svelte';
  import GoogleLink from '$lib/components/public/GoogleLink.svelte';
  import { getSecretLink, type SecretLinkIntent } from '$lib/publicApi';

  const token = page.url.searchParams.get('token') ?? '';

  let loading = $state(true);
  let intent = $state<SecretLinkIntent | null>(null);
  let outcome = $state('');
  let botName = $state('Istota');
  let mark = $state<string | null>(null);

  async function load() {
    loading = true;
    if (!token) {
      outcome = 'dead';
      loading = false;
      return;
    }
    const answer = await getSecretLink(token);
    botName = answer.bot_name ?? botName;
    mark = answer.mark ?? null;
    intent = answer.state === 'live' && answer.intent ? answer.intent : null;
    outcome = intent ? 'live' : answer.state === 'live' ? 'error' : answer.state;
    loading = false;
  }

  onMount(() => {
    void load();
  });

  const shown = $derived(
    outcome === 'dead'
      ? {
          heading: 'This link has expired or was already used',
          variant: 'warn' as const,
          body: `Ask ${botName} for a new one.`,
          retry: false,
        }
      : outcome === 'unreachable'
        ? {
            heading: `Couldn’t reach ${botName}`,
            variant: 'danger' as const,
            body: 'Check the connection and try again.',
            retry: true,
          }
        : {
            heading: 'Something went wrong',
            variant: 'danger' as const,
            body: 'Try again in a moment.',
            retry: true,
          },
  );
</script>

{#if loading}
  <PageLoading />
{:else if intent === 'credential'}
  <CredentialLink {token} />
{:else if intent === 'draft_review'}
  <DraftReviewLink {token} />
{:else if intent === 'google_connect'}
  <GoogleLink {token} />
{:else}
  <PublicPage {botName} {mark} title={shown.heading}>
    <Alert variant={shown.variant} role="note">
      {#snippet children()}
        <p class="notice-body">{shown.body}</p>
      {/snippet}
    </Alert>
    {#if shown.retry}
      <div class="notice-actions control-row">
        <Button variant="primary" size="md" onclick={load}>Try again</Button>
      </div>
    {/if}
  </PublicPage>
{/if}

<style>
  .notice-body {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .notice-actions {
    display: flex;
  }
  .notice-actions :global(button) {
    flex: 1 1 10rem;
    min-height: var(--touch-comfort);
  }
</style>
