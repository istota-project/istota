<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import { AuthError, getMailAliases, setMailAliasOn, type MailAlias } from '$lib/api';
  import { aliasName, isCatchallOff } from '$lib/mail/aliases';
  import { createUrlSelection } from '$lib/navigation/urlSelection.svelte';
  import { getCurrentUser } from '$lib/userContext';
  import {
    Alert,
    Badge,
    Button,
    Card,
    CopyButton,
    CopyField,
    Disclosure,
    EmptyState,
    KebabMenu,
    LoadState,
    Modal,
    Timestamp,
    type KebabItem,
  } from '@minot/ui';
  import { copyText } from '@minot/ui/clipboard';
  import { notifyError, notifyWarning } from '@minot/ui/stores/notices';
  import { failureMessage } from '@minot/ui/ui/failure';
  import { latest } from '@minot/ui/ui/latest';
  import { onDocumentVisible } from '@minot/ui/ui/visibility';
  import AliasFormModal from './AliasFormModal.svelte';
  import AliasMessagesModal from './AliasMessagesModal.svelte';

  /**
   * The user's own addresses at the bot's domain. Everything here acts at once
   * through its own routes, so it is no part of the page's draft and its Save.
   * With catch-all mode off there are none to have, and nothing is drawn.
   */

  /** Domains a row names; the messages have the rest. */
  const ROW_DOMAINS = 3;

  const identity = getCurrentUser();
  let shown = $state(false);
  let list = $state<MailAlias[] | null>(null);
  let sendAs = $state<'off' | 'header' | 'full'>('off');
  let loading = $state(true);
  let error = $state('');
  let adding = $state(false);
  let made = $state<MailAlias | null>(null);
  let switching = $state<number | null>(null);
  let openId = $state<number | null>(null);

  const on = $derived((list ?? []).filter((alias) => alias.status !== 'revoked'));
  const off = $derived((list ?? []).filter((alias) => alias.status === 'revoked'));
  const opened = $derived(list?.find((alias) => alias.id === openId) ?? null);

  const selection = createUrlSelection<{ alias: number | null }>({
    key: 'emailAlias',
    params: ['alias'],
    encode: ({ alias }): Record<string, string> => (alias === null ? {} : { alias: String(alias) }),
    decode: (params) => ({ alias: /^\d+$/.test(params.alias ?? '') ? Number(params.alias) : null }),
    read: () => (list ? { alias: openId } : null),
    apply: ({ alias }) => {
      openId = alias;
      closeIfGone();
    },
  });
  selection.start();

  /** A link can name an alias that is not among the user's own. */
  function closeIfGone() {
    if (!list || openId === null || opened) return;
    selection.replace({ alias: null });
    openId = null;
    notifyWarning('That alias is not one of yours.');
  }

  const loads = latest();

  async function reload() {
    const current = loads.next();
    loading = true;
    error = '';
    try {
      const { aliases, send_as } = await getMailAliases();
      if (!current()) return;
      const first = list === null;
      list = aliases;
      sendAs = send_as;
      shown = true;
      if (first) openId = selection.current()?.alias ?? null;
      closeIfGone();
    } catch (e) {
      if (!current()) return;
      if (e instanceof AuthError) {
        identity.expireSession();
      } else if (isCatchallOff(e)) {
        shown = false;
        list = null;
        adding = false;
      } else {
        error = failureMessage(e, 'Your aliases could not be loaded.');
        shown = true;
      }
    } finally {
      if (current()) loading = false;
    }
  }

  onMount(() => {
    void reload();
    // Mail arrives behind the page.
    const stop = onDocumentVisible(() => void reload());
    return () => {
      stop();
      loads.dispose();
    };
  });

  /** Puts in what a change answered. A read still out is older than it. */
  function put(alias: MailAlias) {
    if (!list) return;
    loads.invalidate();
    loading = false;
    list = list.some((row) => row.id === alias.id)
      ? list.map((row) => (row.id === alias.id ? alias : row))
      : [alias, ...list];
  }

  async function turn(alias: MailAlias, next: boolean) {
    if (switching !== null) return;
    switching = alias.id;
    try {
      put((await setMailAliasOn(alias.id, next)).alias);
    } catch (e) {
      if (e instanceof AuthError) identity.expireSession();
      else notifyError(failureMessage(e));
    } finally {
      switching = null;
    }
  }

  function menu(alias: MailAlias): KebabItem[] {
    const items: KebabItem[] = [
      { label: 'Messages', onSelect: () => selection.push({ alias: alias.id }) },
      {
        label: 'Copy address',
        onSelect: () => void copyText(alias.alias, { label: 'Address copied' }),
      },
    ];
    // A credential's alias goes off with the credential.
    if (alias.purpose !== 'signup') {
      const next = alias.status === 'revoked';
      items.push({
        label: next ? 'Turn on' : 'Turn off',
        disabled: switching !== null,
        onSelect: () => void turn(alias, next),
      });
    }
    return items;
  }

  function domainText(alias: MailAlias): string {
    const named = alias.sender_domains.slice(0, ROW_DOMAINS).join(', ');
    const more = alias.sender_domain_count - Math.min(alias.sender_domains.length, ROW_DOMAINS);
    return more > 0 ? `${named} and ${more} more` : named;
  }
</script>

{#snippet rows(aliases: MailAlias[])}
  <ul class="divided-list">
    {#each aliases as alias (alias.id)}
      <li class="alias">
        <div class="alias-main">
          <span class="alias-name">
            <span>{aliasName(alias)}</span>
            {#if alias.purpose === 'discard'}<Badge size="sm">Mail not kept</Badge>{/if}
          </span>
          <span class="alias-address">
            <span class="mono">{alias.alias}</span>
            <CopyButton
              text={alias.alias}
              label="Copy the address for {aliasName(alias)}"
              copiedLabel="Address copied"
            />
          </span>
          <span class="caption">
            {#if alias.last_received_at}
              Last mail <Timestamp value={alias.last_received_at} format="relative" />.
              {#if alias.sender_domain_count}Mail from {domainText(alias)}.{/if}
            {:else}
              No mail yet.
            {/if}
          </span>
          {#if alias.credential}
            <span class="caption">
              Belongs to the credential <span class="mono">{alias.credential}</span>. Remove it in
              <a href="{base}/settings/credentials">Credentials</a> to turn this address off.
            </span>
          {/if}
        </div>
        <KebabMenu items={menu(alias)} ariaLabel="Actions for {aliasName(alias)}" />
      </li>
    {/each}
  </ul>
{/snippet}

{#if shown}
  <Card
    title="Aliases"
    description="Addresses to give to a shop or a newsletter instead of your own. Changes here apply at once, without Save."
  >
    {#snippet actions()}
      {#if list}
        <Button variant="pill" size="sm" onclick={() => (adding = true)}>+ New alias</Button>
      {/if}
    {/snippet}
    <LoadState scope="card" {loading} {error} hasData={!!list} onRetry={reload}>
      {#if list}
        {#if sendAs === 'header'}
          <Alert appearance="inline" variant="info">
            Istota can answer from an alias, but its own address stays visible in the raw message.
          </Alert>
        {:else if sendAs === 'full' && on.length}
          <p class="caption">Istota can answer mail from the alias it was sent to.</p>
        {/if}
        {#if on.length}
          {@render rows(on)}
        {:else if off.length}
          <EmptyState size="sm">All your aliases are turned off.</EmptyState>
        {:else}
          <EmptyState size="sm">
            Make an address for a signup or a subscription. Mail to it reaches you here, and you can
            turn it off.
          </EmptyState>
        {/if}
        {#if off.length}
          <Disclosure summary="Turned off ({off.length})">
            <p class="caption">Mail to these is dropped. What came before is still here to read.</p>
            {@render rows(off)}
          </Disclosure>
        {/if}
      {/if}
    </LoadState>
  </Card>
{/if}

{#if adding}
  <AliasFormModal
    onMade={(alias) => {
      put(alias);
      adding = false;
      made = alias;
    }}
    onCancel={() => (adding = false)}
  />
{/if}

{#if made}
  <Modal open title="Your new alias" width="30rem" onOpenChange={(next) => !next && (made = null)}>
    <CopyField
      label="Address"
      value={made.alias}
      monospace
      description={made.purpose === 'discard'
        ? 'Give it out in place of your own. Mail to it is not kept.'
        : 'Give it out in place of your own. You are told when mail to it arrives.'}
    />
    {#snippet footer()}
      <Button variant="primary" size="sm" onclick={() => (made = null)}>Done</Button>
    {/snippet}
  </Modal>
{/if}

{#if opened}
  {#key opened.id}
    <AliasMessagesModal alias={opened} onClose={() => selection.replace({ alias: null })} />
  {/key}
{/if}

<style>
  .alias {
    display: flex;
    align-items: flex-start;
    gap: var(--space-2);
  }
  .alias-main {
    display: flex;
    flex-direction: column;
    flex: 1;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .alias-name {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2);
  }
  .alias-address {
    display: flex;
    align-items: center;
    gap: var(--space-1);
    min-width: 0;
    font-size: var(--text-sm);
    color: var(--text-secondary);
  }
</style>
