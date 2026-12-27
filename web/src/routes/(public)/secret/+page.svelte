<script lang="ts">
  /**
   * A one-use secret link, signed out. The web server answers
   * `/istota/secret?token=` with this document whatever the token: a
   * credential link, a held-mail review link (`draft_review`), a Google
   * connect link (`google_connect`), a scheduled job's approval link
   * (`job_approval`), a link that opens a relic on one device
   * (`relic_device`), one that shares it (`relic_share`), or a dead one.
   *
   * The token comes from the address. `getSecretLink` says which link it is,
   * and that link's own component reads its view and answers. A link that died
   * between the address and the lookup gets the server's words for it, so a
   * guess learns nothing about what it was.
   *
   * The address may carry `lang`, the link user's language when it is not
   * English, and the lookup forwards it. The page's own states (a dead link,
   * an unreachable server, an error) are drawn from the strings an answer
   * carried, else in English; with no answer there are no strings, so an
   * unreachable server stays English and `<html lang>` is not set from the
   * address alone.
   */
  import { onMount } from 'svelte';
  import { page } from '$app/state';
  import { Alert, Button, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import CredentialLink from '$lib/components/public/CredentialLink.svelte';
  import DraftReviewLink from '$lib/components/public/DraftReviewLink.svelte';
  import GoogleLink from '$lib/components/public/GoogleLink.svelte';
  import JobApprovalLink from '$lib/components/public/JobApprovalLink.svelte';
  import RelicDevice from '$lib/components/public/RelicDevice.svelte';
  import RelicShare from '$lib/components/public/RelicShare.svelte';
  import { translator, type Strings } from '$lib/i18n/strings';
  import { getSecretLink, type SecretLinkIntent } from '$lib/publicApi';

  const token = page.url.searchParams.get('token') ?? '';
  const hint = page.url.searchParams.get('lang') ?? '';

  let loading = $state(true);
  let intent = $state<SecretLinkIntent | null>(null);
  let outcome = $state('');
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let lang = $state<string | undefined>(undefined);
  let strings = $state<Strings | undefined>(undefined);
  const t = $derived(translator(strings));

  async function load() {
    loading = true;
    if (!token) {
      outcome = 'dead';
      loading = false;
      return;
    }
    const answer = await getSecretLink(token, hint);
    botName = answer.bot_name ?? botName;
    mark = answer.mark ?? null;
    // A live answer's strings are its intent page's, which words itself.
    if (answer.state !== 'live' && answer.strings) {
      strings = answer.strings;
      lang = answer.lang;
    }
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
          heading: t('page.secret_route.dead_heading', 'This link has expired or was already used'),
          variant: 'warn' as const,
          body: t('page.secret_route.dead_body', 'Ask {bot_name} for a new one.', {
            bot_name: botName,
          }),
          retry: false,
        }
      : outcome === 'unreachable'
        ? {
            heading: t('page.secret_route.unreachable_heading', 'Couldn’t reach {bot_name}', {
              bot_name: botName,
            }),
            variant: 'danger' as const,
            body: t('page.secret_route.unreachable_body', 'Check the connection and try again.'),
            retry: true,
          }
        : {
            heading: t('page.secret_route.error_heading', 'Something went wrong'),
            variant: 'danger' as const,
            body: t('page.secret_route.error_body', 'Try again in a moment.'),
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
{:else if intent === 'job_approval'}
  <JobApprovalLink {token} />
{:else if intent === 'relic_device'}
  <RelicDevice {token} />
{:else if intent === 'relic_share'}
  <RelicShare {token} />
{:else}
  <PublicPage {botName} {mark} title={shown.heading} {t} {lang}>
    <Alert variant={shown.variant} role="note">
      {#snippet children()}
        <p class="notice-body">{shown.body}</p>
      {/snippet}
    </Alert>
    {#if shown.retry}
      <div class="notice-actions control-row">
        <Button variant="primary" size="md" onclick={load}
          >{t('page.secret_route.try_again', 'Try again')}</Button
        >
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
