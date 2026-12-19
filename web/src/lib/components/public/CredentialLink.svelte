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
   *
   * Every fixed string goes through `t` with its English beside its id. An
   * answer that knows the link's user carries `lang` and the page's `strings`,
   * and the caution comes already in that language; the page keeps the last
   * strings it got, so a dead answer after a translated page stays translated.
   * The store's refusal sentence is the server's and stays English.
   */
  import { onMount } from 'svelte';
  import { Lock } from '@lucide/svelte';
  import { Alert, Button, Field, FormStack, Input, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import { translator, type Strings } from '$lib/i18n/strings';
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
  let lang = $state<string | undefined>(undefined);
  let strings = $state<Strings | undefined>(undefined);
  const t = $derived(translator(strings));

  let username = $state('');
  let value = $state('');
  let busy = $state<'save' | 'cancel' | null>(null);
  /** A refused value: the field it concerns, or null to show it above the form. */
  let refused = $state<{ field: 'value' | 'username' | null; text: string } | null>(null);

  /** Take an answer's language, when it carries one; keep the last otherwise. */
  function adopt(answer: { lang?: string; strings?: Strings }) {
    if (answer.strings) {
      strings = answer.strings;
      lang = answer.lang;
    }
  }

  function notice(state: string): Notice {
    const formAgain = t(
      'page.secret.open_form_again_body',
      'Nothing was stored. Open the form again and try again.',
    );
    const openFormAgain = t('page.secret.open_form_again', 'Open the form again');
    const openLinkAgain = t('page.secret.open_link_again', 'Open the link again');
    const tryAgain = t('page.secret.try_again', 'Try again');
    switch (state) {
      case 'stored':
        return {
          heading: t('page.secret.stored_heading', 'Saved'),
          variant: 'success',
          body: t(
            'page.secret.stored_body',
            'The password for {name} is stored. You can close this page and go back to the chat.',
            { name: credential?.name ?? t('page.secret.this_credential', 'this credential') },
          ),
        };
      case 'cancelled':
        return {
          heading: t('page.secret.cancelled_heading', 'Link cancelled'),
          variant: 'info',
          body: t('page.secret.cancelled_body', 'Nothing was stored. You can close this page.'),
        };
      case 'closed':
        return {
          heading: t('page.secret.closed_heading', 'This link is closed'),
          variant: 'danger',
          body: t(
            'page.secret.closed_body',
            'It failed too many times, so nothing was stored. Ask {bot_name} for a new one.',
            { bot_name: botName },
          ),
        };
      case 'dead':
        return {
          heading: t('page.secret.dead_heading', 'This link has expired or was already used'),
          variant: 'warn',
          body: t('page.secret.dead_body', 'Ask {bot_name} for a new one.', { bot_name: botName }),
        };
      case 'other_account':
        return {
          heading: t('page.secret.other_account_heading', 'This link belongs to another account'),
          variant: 'warn',
          body: t(
            'page.secret.other_account_body',
            'Sign out first, or open the link where you are not signed in.',
          ),
        };
      case 'expired':
        return {
          heading: t('page.secret.expired_heading', 'This form expired'),
          variant: 'warn',
          body: formAgain,
          reload: openFormAgain,
        };
      case 'forbidden':
      case 'invalid_request':
        return {
          heading: t('page.secret.interrupted_heading', 'This form was interrupted'),
          variant: 'warn',
          body: formAgain,
          reload: openFormAgain,
        };
      case 'unreachable':
        return {
          heading: t('page.secret.unreachable_heading', 'Couldn’t reach {bot_name}', {
            bot_name: botName,
          }),
          variant: 'danger',
          body: answered
            ? t(
                'page.secret.unreachable_answered',
                'The password may not have been saved. Open the link again to see whether it still works.',
              )
            : t('page.secret.unreachable_body', 'Check the connection and try again.'),
          reload: answered ? openLinkAgain : tryAgain,
        };
      default:
        return {
          heading: t('page.secret.error_heading', 'Something went wrong'),
          variant: 'danger',
          body: answered
            ? t(
                'page.secret.error_answered',
                'Nothing was stored. Open the link again and try again.',
              )
            : t('page.secret.error_body', 'Try again in a moment.'),
          reload: answered ? openLinkAgain : tryAgain,
        };
    }
  }

  async function load() {
    loading = true;
    answered = false;
    refused = null;
    const view = await getCredentialLink(token);
    adopt(view);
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
    adopt(result);
    if (result.state === 'retry') {
      const left = result.tries_left ?? 0;
      const field =
        result.field === 'value' || (result.field === 'username' && credential.asks_username)
          ? result.field
          : null;
      const tries =
        left === 1
          ? t('page.secret.tries_left_one', '{count} try left.', { count: left })
          : t('page.secret.tries_left_other', '{count} tries left.', { count: left });
      refused = {
        field,
        text: `${result.message ?? t('page.secret.refused', 'That was refused.')} ${tries}`,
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
    adopt(result);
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
    shown
      ? shown.heading
      : credential?.existing
        ? t('page.secret.update_heading', 'Update a password')
        : t('page.secret.enter_heading', 'Enter a password'),
  );
</script>

{#if loading}
  <PageLoading />
{:else}
  <PublicPage {botName} {mark} title={heading} {t} {lang}>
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
        <dt>{t('page.secret.credential', 'Credential')}</dt>
        <dd><code>{credential.name}</code></dd>
        <dt>{t('page.secret.used_on', 'Used on')}</dt>
        <dd>
          {credential.hosts.length
            ? credential.hosts.join(', ')
            : t('page.secret.no_site', 'No site yet')}
        </dd>
        <dt>{t('page.secret.account', 'Account')}</dt>
        <dd>{credential.display_name}</dd>
        <dt>{t('page.secret.expires', 'Link expires')}</dt>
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
            label={t('page.secret.username', 'Username')}
            description={credential.username_set
              ? t('page.secret.username_keep', 'Leave it empty to keep the stored one.')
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
          label={t('page.secret.password', 'Password')}
          description={t(
            'page.secret.password_help',
            'This goes straight to {bot_name}’s credential store, not into the chat.',
            { bot_name: botName },
          )}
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
            disabled={busy === 'cancel'}>{t('page.secret.save', 'Save')}</Button
          >
          <Button
            variant="secondary"
            size="md"
            onclick={cancel}
            loading={busy === 'cancel'}
            disabled={busy === 'save'}>{t('page.secret.cancel_link', 'Cancel this link')}</Button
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
    gap: var(--space-2);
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
