<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { base } from '$app/paths';
  import { AuthError, type ForgeAccount, type ForgeAccountsSettings } from '$lib/api';
  import {
    Alert,
    Badge,
    Button,
    Card,
    ConfirmDialog,
    Field,
    FormModal,
    FormStack,
    Input,
    KebabMenu,
    type BadgeVariant,
    type KebabItem,
  } from '@minot/ui';
  import { notifyError } from '@minot/ui/stores/notices';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { latest } from '@minot/ui/ui/latest';
  import FirstLine from '$lib/components/workspace/FirstLine.svelte';
  import RowText from '$lib/components/workspace/RowText.svelte';
  import { forgeTerms, serverName, type ForgeAccountsApi } from '$lib/settings/forgeAccounts';
  import ForgeAccountFormModal from './ForgeAccountFormModal.svelte';

  let {
    api,
    shown = $bindable(false),
    onSignedOut,
  }: {
    /** Read once, at mount: key the card on its owner. */
    api: ForgeAccountsApi;
    /** Whether there is a card: not until the first answer, and not after a 404. */
    shown?: boolean;
    onSignedOut: () => void;
  } = $props();

  let settings = $state<ForgeAccountsSettings | null>(null);
  let loadError = $state('');
  let form = $state<ForgeAccount | null>(null);
  const disconnecting = createConfirm<ForgeAccount>();

  let identityOpen = $state(false);
  let identityName = $state('');
  let identityEmail = $state('');
  let identityErrors: Record<string, string> = $state({});
  let removingIdentity = $state(false);

  const writable = $derived(!!settings && !settings.refusal);
  const inTasks = $derived(!!settings?.used_in.tasks);
  const inDevbox = $derived(!!settings?.used_in.devbox);
  const description = $derived.by(() => {
    if (!settings) return 'Your own accounts on Git servers.';
    const users = !inDevbox
      ? 'Your tasks use'
      : inTasks
        ? 'Your tasks and your devbox use'
        : 'Your devbox uses';
    return `Your own accounts on Git servers. ${users} them to clone, push and open merge or pull requests.`;
  });

  const loads = latest();
  onDestroy(() => loads.dispose());
  onMount(() => void load());

  // A 404 is a user with no use for an account: no card and no error. A reload
  // that fails leaves the list on screen and says so out of band; a first load
  // that fails has only the card to say it in.
  async function load() {
    const current = loads.next();
    try {
      const answer = await api.load();
      if (!current()) return;
      settings = answer;
      loadError = '';
      shown = !!answer;
    } catch (e) {
      if (!current()) return;
      if (e instanceof AuthError) {
        onSignedOut();
        return;
      }
      if ((e as { status?: number }).status === 404) {
        settings = null;
        loadError = '';
        shown = false;
        return;
      }
      const message = (e as Error).message || 'The Git accounts could not be loaded.';
      if (settings) notifyError(message);
      else loadError = message;
      shown = true;
    }
  }

  function status(account: ForgeAccount): { label: string; variant: BadgeVariant } {
    if (account.state === 'none') return { label: 'Not connected', variant: 'neutral' };
    if (account.state === 'unreadable') return { label: 'Reconnect needed', variant: 'danger' };
    if (account.has_grant === false) return { label: 'No access', variant: 'warn' };
    return { label: 'Connected', variant: 'success' };
  }

  function details(account: ForgeAccount): string {
    const parts: string[] = [];
    if (account.default_owner)
      parts.push(`${forgeTerms(account.forge).owner} ${account.default_owner}`);
    if (account.reviewer) parts.push(`Reviewer ${account.reviewer}`);
    return parts.join(' · ');
  }

  function menu(account: ForgeAccount): KebabItem[] {
    const items: KebabItem[] = [];
    if (account.state === 'connected')
      items.push({ label: 'Edit', disabled: !writable, onSelect: () => (form = account) });
    items.push({
      label: 'Disconnect',
      danger: true,
      disabled: !writable,
      onSelect: () => disconnecting.ask(account),
    });
    return items;
  }

  const disconnectMessage = $derived.by(() => {
    const target = disconnecting.target;
    if (!target) return '';
    const users = !inDevbox ? 'Tasks' : inTasks ? 'Tasks and your devbox' : 'Your devbox';
    const host = target.url ? serverName(target.url) : target.label;
    return `${users} will have no access to ${host}. The token keeps working until you revoke it there.`;
  });

  async function change(work: () => Promise<unknown>, failed: string) {
    try {
      await work();
    } catch (e) {
      if (e instanceof AuthError) onSignedOut();
      else notifyError((e as Error).message || failed);
      return;
    }
    void load();
  }

  const identityMenu: KebabItem[] = $derived([
    { label: 'Edit', disabled: !writable, onSelect: editIdentity },
    {
      label: 'Remove',
      danger: true,
      disabled: !writable,
      onSelect: () => (removingIdentity = true),
    },
  ]);

  function editIdentity() {
    identityName = settings?.identity?.name ?? '';
    identityEmail = settings?.identity?.email ?? '';
    identityErrors = {};
    identityOpen = true;
  }

  async function saveIdentity() {
    identityErrors = {};
    try {
      await api.saveIdentity({ name: identityName.trim(), email: identityEmail.trim() });
    } catch (e) {
      if (e instanceof AuthError) {
        onSignedOut();
        return;
      }
      const error = e as Error & { field?: string | null };
      if (error.field === 'name' || error.field === 'email') {
        identityErrors = { [error.field]: error.message };
        return false;
      }
      throw e;
    }
    void load();
  }
</script>

{#if shown}
  <Card title="Git accounts" {description}>
    {#if !settings}
      <Alert appearance="inline" variant="danger" role="alert"
        >{loadError}
        {#snippet actions()}<Button variant="secondary" size="sm" onclick={load}>Retry</Button
          >{/snippet}
      </Alert>
    {:else}
      {#if settings.refusal}<Alert appearance="inline" variant="info">{settings.refusal}</Alert
        >{/if}
      <ul class="divided-list">
        {#each settings.forges as account (account.forge)}
          {@const badge = status(account)}
          {@const more = details(account)}
          <li class="git-account">
            <RowText>
              {#snippet name()}{account.label}{/snippet}
              {#snippet badges()}<Badge size="sm" variant={badge.variant}>{badge.label}</Badge
                >{/snippet}
              {#if account.state === 'connected'}
                <span class="caption"
                  >{account.username ? `${account.username} at ` : ''}{serverName(
                    account.url,
                  )}</span
                >
                {#if more}<span class="caption">{more}</span>{/if}
                {#if account.has_grant === false}
                  <span class="caption"
                    >No task may use this account. Allow it in <a href="{base}/settings/credentials"
                      >Credentials</a
                    >.</span
                  >
                {/if}
              {:else if account.state === 'unreadable'}
                <span class="caption">The saved token can no longer be read.</span>
              {/if}
            </RowText>
            <FirstLine>
              {#if account.state !== 'connected'}
                <Button
                  variant="secondary"
                  size="sm"
                  ariaLabel="Connect {account.label}"
                  disabled={!writable}
                  onclick={() => (form = account)}>Connect</Button
                >
              {/if}
              {#if account.state !== 'none'}
                <KebabMenu items={menu(account)} ariaLabel="Actions for {account.label}" />
              {/if}
            </FirstLine>
          </li>
        {/each}
        <!-- A task and a devbox both use it only for somebody who may develop. -->
        {#if inTasks || settings.identity}
          <li class="git-account">
            <RowText>
              {#snippet name()}Commit identity{/snippet}
              {#snippet badges()}{#if !settings?.identity}<Badge size="sm">Not set</Badge
                  >{/if}{/snippet}
              {#if settings.identity}
                <span class="caption">{settings.identity.name} · {settings.identity.email}</span>
              {:else}
                <span class="caption"
                  >The name and email on the commits your tasks make. Without them, a task chooses
                  its own.</span
                >
              {/if}
            </RowText>
            <FirstLine>
              {#if settings.identity}
                <KebabMenu items={identityMenu} ariaLabel="Actions for commit identity" />
              {:else}
                <Button
                  variant="secondary"
                  size="sm"
                  ariaLabel="Set commit identity"
                  disabled={!writable}
                  onclick={editIdentity}>Set</Button
                >
              {/if}
            </FirstLine>
          </li>
        {/if}
      </ul>
    {/if}
  </Card>
{/if}

{#if form && settings}
  <ForgeAccountFormModal
    account={form}
    tokenReadable={inTasks && !settings.broker_enabled}
    save={api.saveAccount}
    onClose={() => (form = null)}
    onSaved={load}
    {onSignedOut}
  />
{/if}

<FormModal
  bind:open={identityOpen}
  title="Commit identity"
  description="The name and email on the commits your tasks make."
  onSubmit={saveIdentity}
  onCancel={() => (identityOpen = false)}
>
  <FormStack>
    <Field label="Name" error={identityErrors.name}
      ><Input
        bind:value={identityName}
        invalid={!!identityErrors.name}
        autocomplete="name"
      /></Field
    >
    <Field label="Email" error={identityErrors.email}
      ><Input
        bind:value={identityEmail}
        invalid={!!identityErrors.email}
        type="email"
        autocomplete="email"
        placeholder="you@example.com"
      /></Field
    >
  </FormStack>
</FormModal>

<ConfirmDialog
  bind:open={disconnecting.open}
  title="Disconnect {disconnecting.target?.label ?? ''}"
  message={disconnectMessage}
  confirmLabel="Disconnect"
  busyLabel="Disconnecting…"
  onConfirm={() => {
    const target = disconnecting.target;
    if (target)
      return change(
        () => api.deleteAccount(target.forge),
        'The account could not be disconnected.',
      );
  }}
/>

<ConfirmDialog
  bind:open={removingIdentity}
  title="Remove commit identity"
  message="Are you sure you want to remove your name and email? Tasks then choose the author of a commit themselves."
  confirmLabel="Remove"
  busyLabel="Removing…"
  onConfirm={() => change(api.deleteIdentity, 'The commit identity could not be removed.')}
/>

<style>
  .git-account {
    display: flex;
    align-items: center;
    gap: var(--space-2);
  }
</style>
