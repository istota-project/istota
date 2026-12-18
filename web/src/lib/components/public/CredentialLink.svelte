<script lang="ts">
  /**
   * A credential link (`credential`), signed out: the one-use page where the
   * user types a password, and optionally a username, straight into the
   * credential store instead of the chat. `routes/(public)/secret` renders it
   * once the address's token turns out to be one.
   *
   * The view (`getCredentialLink`) brings what the link stores into, the
   * expiry, the caution a link not asked for cleanly carries, the bot's name
   * and mark, and the CSRF token Save and Cancel this link post back. Every
   * outcome is a fixed heading and sentence keyed on the server's state. The
   * one sentence the server words is a refused value's (`retry`), the store's
   * fixed rule for the field it names, shown beside that field; it never holds
   * what was typed, and the password field is cleared for the next try.
   *
   * A dead link says nothing about what was behind it: an unknown token, a
   * used one and an expired one get the same words.
   */
  import { onMount } from 'svelte';
  import { Lock } from '@lucide/svelte';
  import { Alert, Button, Field, FormStack, Input, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import {
    cancelCredentialLink,
    getCredentialLink,
    saveCredentialLink,
    type CredentialLink,
  } from '$lib/publicApi';

  interface Props {
    /** The link's token, from the page's address. */
    token: string;
  }

  let { token }: Props = $props();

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
  /** Whether the outcome answers a Save or a cancel rather than the page load. */
  let answered = $state(false);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let csrf = $state('');
  let credential = $state<CredentialLink | null>(null);
  let expires = $state('');
  let caution = $state<string | null>(null);

  let username = $state('');
  let value = $state('');
  let busy = $state<'save' | 'cancel' | null>(null);
  /** A refused value: the field it concerns, or null to show it above the form. */
  let refused = $state<{ field: 'value' | 'username' | null; text: string } | null>(null);

  function notice(state: string): Notice {
    switch (state) {
      case 'stored':
        return {
          heading: 'Saved',
          variant: 'success',
          body: `The password for ${credential?.name ?? 'this credential'} is stored. You can close this page and go back to the chat.`,
        };
      case 'cancelled':
        return {
          heading: 'Link cancelled',
          variant: 'info',
          body: 'Nothing was stored. You can close this page.',
        };
      case 'closed':
        return {
          heading: 'This link is closed',
          variant: 'danger',
          body: `It failed too many times, so nothing was stored. Ask ${botName} for a new one.`,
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
          body: 'Nothing was stored. Open the form again and try again.',
          reload: 'Open the form again',
        };
      case 'forbidden':
      case 'invalid_request':
        return {
          heading: 'This form was interrupted',
          variant: 'warn',
          body: 'Nothing was stored. Open the form again and try again.',
          reload: 'Open the form again',
        };
      case 'unreachable':
        return {
          heading: `Couldn’t reach ${botName}`,
          variant: 'danger',
          body: answered
            ? 'The password may not have been saved. Open the link again to see whether it still works.'
            : 'Check the connection and try again.',
          reload: answered ? 'Open the link again' : 'Try again',
        };
      default:
        return {
          heading: 'Something went wrong',
          variant: 'danger',
          body: answered
            ? 'Nothing was stored. Open the link again and try again.'
            : 'Try again in a moment.',
          reload: answered ? 'Open the link again' : 'Try again',
        };
    }
  }

  async function load() {
    loading = true;
    answered = false;
    refused = null;
    const view = await getCredentialLink(token);
    botName = view.bot_name ?? botName;
    mark = view.mark ?? null;
    csrf = view.csrf ?? '';
    credential = view.state === 'pending' && view.credential ? view.credential : null;
    expires = view.expires ?? '';
    caution = view.caution ?? null;
    outcome = credential ? 'pending' : view.state === 'pending' ? 'error' : view.state;
    loading = false;
  }

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (!credential || busy) return;
    busy = 'save';
    refused = null;
    const result = await saveCredentialLink(
      token,
      value,
      credential.asks_username ? username : '',
      csrf,
    );
    busy = null;
    if (result.state === 'retry') {
      const left = result.tries_left ?? 0;
      const field =
        result.field === 'value' || (result.field === 'username' && credential.asks_username)
          ? result.field
          : null;
      refused = {
        field,
        text: `${result.message ?? 'That was refused.'} ${left} ${left === 1 ? 'try' : 'tries'} left.`,
      };
      value = '';
      return;
    }
    answered = true;
    outcome = result.state;
  }

  async function cancel() {
    if (!credential || busy) return;
    busy = 'cancel';
    const result = await cancelCredentialLink(token, csrf);
    busy = null;
    answered = true;
    outcome = result.state;
  }

  onMount(() => {
    void load();
  });

  const shown = $derived(outcome && outcome !== 'pending' ? notice(outcome) : null);
  /** A refusal about neither field, shown above the form. */
  const aboveForm = $derived(refused && !refused.field ? refused.text : '');
  const heading = $derived(
    shown ? shown.heading : credential?.existing ? 'Update a password' : 'Enter a password',
  );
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
    {:else if credential}
      <dl class="kv link-summary">
        <dt>Credential</dt>
        <dd><code>{credential.name}</code></dd>
        <dt>Used on</dt>
        <dd>{credential.hosts.length ? credential.hosts.join(', ') : 'No site yet'}</dd>
        <dt>Account</dt>
        <dd>{credential.display_name}</dd>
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
      {#if aboveForm}
        <Alert variant="danger" role="alert">
          {#snippet children()}
            <p class="notice-body">{aboveForm}</p>
          {/snippet}
        </Alert>
      {/if}
      <FormStack as="form" onsubmit={save}>
        {#if credential.asks_username}
          <Field
            label="Username"
            description={credential.username_set
              ? 'Leave it empty to keep the stored one.'
              : undefined}
            error={refused?.field === 'username' ? refused.text : undefined}
          >
            <Input
              bind:value={username}
              name="username"
              autocomplete="username"
              autocapitalize="off"
              autocorrect="off"
              spellcheck={false}
              invalid={refused?.field === 'username'}
            />
          </Field>
        {/if}
        <Field
          label="Password"
          description={`This goes straight to ${botName}’s credential store, not into the chat.`}
          error={refused?.field === 'value' ? refused.text : undefined}
          required
        >
          <Input
            type="password"
            revealable
            bind:value
            name="value"
            autocomplete="current-password"
            autocapitalize="off"
            autocorrect="off"
            spellcheck={false}
            required
            invalid={refused?.field === 'value'}
          />
        </Field>
        <div class="link-actions control-row">
          <Button
            type="submit"
            variant="primary"
            size="md"
            icon={Lock}
            loading={busy === 'save'}
            disabled={busy === 'cancel'}>Save</Button
          >
          <Button
            variant="secondary"
            size="md"
            onclick={cancel}
            loading={busy === 'cancel'}
            disabled={busy === 'save'}>Cancel this link</Button
          >
        </div>
      </FormStack>
    {/if}
  </PublicPage>
{/if}

<style>
  .notice-body {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .notice-actions,
  .link-actions {
    display: flex;
    flex-wrap: wrap;
  }
  /* The thumb height of the review page's buttons, at one weight per row. */
  .notice-actions :global(button),
  .link-actions :global(button) {
    flex: 1 1 10rem;
    min-height: var(--touch-comfort);
  }
  .link-summary {
    margin: 0;
  }
</style>
