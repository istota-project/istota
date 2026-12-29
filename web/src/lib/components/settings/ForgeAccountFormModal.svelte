<script lang="ts">
  import { untrack } from 'svelte';
  import { AuthError, type ForgeAccount, type ForgeAccountInput } from '$lib/api';
  import { Alert, Field, FormModal, FormStack, Input, SecretField } from '@minot/ui';
  import {
    forgeTerms,
    isServerAddress,
    sameServer,
    tokenPageUrl,
  } from '$lib/settings/forgeAccounts';

  let {
    account,
    tokenReadable = false,
    save,
    onClose,
    onSaved,
    onSignedOut,
  }: {
    account: ForgeAccount;
    /** Tasks use the account and nothing keeps its token from them. */
    tokenReadable?: boolean;
    save: (forge: string, input: ForgeAccountInput) => Promise<unknown>;
    onClose: () => void;
    onSaved: () => void;
    onSignedOut: () => void;
  } = $props();

  // Read once: the form is mounted per open, and a reload behind it must not
  // rewrite what the user is typing.
  const start = untrack(() => account);
  const editing = start.state === 'connected';
  const terms = forgeTerms(start.forge);

  const several = (terms.token?.scopes.length ?? 0) > 1;
  const setTo = terms.token?.level ? ` set to ${terms.token.level}` : '';
  const scopesSuffix = several ? `scopes${setTo && `, each${setTo}`}` : `scope${setTo}`;

  let open = $state(true);
  let busy = $state(false);
  let errors: Record<string, string> = $state({});

  let url = $state(start.url || start.default_url);
  let token = $state('');
  let username = $state(start.username);
  let defaultOwner = $state(start.default_owner);
  let reviewer = $state(start.reviewer);

  const SHOWN = new Set(['url', 'token', 'username', 'default_owner', 'reviewer']);

  const keepsToken = $derived(editing && sameServer(url, start.url));
  const tokenPage = $derived(tokenPageUrl(start.forge, url));
  const reviewsOwnWork = $derived(
    reviewer.trim() !== '' && reviewer.trim().toLowerCase() === username.trim().toLowerCase(),
  );

  function close() {
    token = '';
    onClose();
  }

  async function submit() {
    const entered = token.trim();
    const blank = !url.trim();
    const missing: Record<string, string> = {};
    if (blank) missing.url = 'Enter the server address';
    if (!entered && !keepsToken && (blank || isServerAddress(url)))
      missing.token = 'Enter the access token for this server address';
    errors = missing;
    if (Object.keys(missing).length) return false;
    busy = true;
    try {
      await save(start.forge, {
        url: url.trim(),
        ...(entered ? { token: entered } : {}),
        username: username.trim(),
        default_owner: defaultOwner.trim(),
        reviewer: reviewer.trim(),
      });
      token = '';
      onSaved();
      onClose();
    } catch (e) {
      if (e instanceof AuthError) {
        token = '';
        onSignedOut();
        onClose();
        return;
      }
      const error = e as Error & { field?: string | null };
      if (error.field && SHOWN.has(error.field)) {
        errors = { [error.field]: error.message };
        return false;
      }
      throw new Error(error.message || 'The account could not be saved.');
    } finally {
      busy = false;
    }
  }
</script>

<FormModal
  bind:open
  title={editing ? `Edit ${start.label} account` : `Connect ${start.label}`}
  submitLabel={editing ? 'Save' : 'Connect'}
  onSubmit={submit}
  onCancel={close}
>
  <div class="account-form">
    <FormStack disabled={busy}>
      {#if tokenReadable}
        <Alert appearance="inline" variant="warn"
          >Your tasks can read this token, because the credential broker is off on this server.</Alert
        >
      {/if}
      <Field label="Server URL" error={errors.url}
        ><Input
          type="url"
          bind:value={url}
          invalid={!!errors.url}
          autocomplete="off"
          monospace
          placeholder="https://git.example.com"
        /></Field
      >
      <div class="vstack" style:--vstack-gap="var(--space-1)">
        <SecretField
          label="Access token"
          configured={keepsToken}
          value={token}
          required={!keepsToken}
          error={errors.token}
          onValueChange={(next) => (token = next)}
        />
        <p class="caption">
          {#if keepsToken}Leave blank to keep the stored token.
          {:else if editing}The address changed, so enter a token for this server.
          {/if}
          {#if terms.token}
            A token needs the {#each terms.token.scopes as scope, i (scope)}{i ? ' and ' : ''}<code
                >{scope}</code
              >{/each}
            {scopesSuffix}.
          {/if}
          {#if tokenPage}<a href={tokenPage} target="_blank" rel="noopener noreferrer"
              >Create a token</a
            >{/if}
        </p>
      </div>
      <Field label="Username" optional error={errors.username}
        ><Input
          bind:value={username}
          invalid={!!errors.username}
          autocomplete="off"
          autocapitalize="none"
        /></Field
      >
      <Field
        label={terms.owner}
        optional
        error={errors.default_owner}
        description="Where Istota looks for a repository you name without its owner."
        ><Input
          bind:value={defaultOwner}
          invalid={!!errors.default_owner}
          autocomplete="off"
          autocapitalize="none"
        /></Field
      >
      <Field
        label="Reviewer"
        optional
        error={errors.reviewer}
        description="The username asked to review each {terms.request} Istota opens."
        warning={reviewsOwnWork
          ? "This is the account's own username, so nobody else would be asked to review."
          : undefined}
        ><Input
          bind:value={reviewer}
          invalid={!!errors.reviewer}
          autocomplete="off"
          autocapitalize="none"
        /></Field
      >
    </FormStack>
  </div>
</FormModal>

<style>
  /* A refusal can quote a host of any length, and has to be read whole. */
  .account-form {
    overflow-wrap: anywhere;
  }
  .account-form .caption {
    margin: 0;
  }
</style>
