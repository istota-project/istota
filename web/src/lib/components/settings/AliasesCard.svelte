<script lang="ts">
  import { base } from '$app/paths';
  import { onMount } from 'svelte';
  import { AuthError, getMailAliases, setMailAliasOn, type MailAlias } from '$lib/api';
  import { aliasName, isCatchallOff } from '$lib/mail/aliases';
  import { createUrlSelection } from '$lib/navigation/urlSelection.svelte';
  import { getCurrentUser } from '$lib/userContext';
  import {
    Badge,
    Button,
    Card,
    CopyButton,
    CopyField,
    DataTable,
    Disclosure,
    EmptyState,
    KebabMenu,
    LoadState,
    Modal,
    Timestamp,
    type DataTableColumn,
    type KebabItem,
  } from '@minot/ui';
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

  const columns: DataTableColumn<MailAlias>[] = [
    {
      key: 'name',
      label: 'For',
      value: aliasName,
      grow: true,
      primary: true,
      class: 'alias-cell alias-name-cell',
    },
    {
      key: 'address',
      label: 'Address',
      value: (a) => a.alias,
      class: 'alias-cell alias-address-cell',
    },
    {
      key: 'last',
      label: 'Last mail',
      value: (a) => a.last_received_at,
      align: 'end',
      class: 'alias-cell alias-last-cell',
    },
    { key: 'actions', label: '', value: () => null, class: 'col-actions' },
  ];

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
        error = 'Could not load your aliases.';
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
    const items: KebabItem[] = [{ label: 'Messages', onSelect: () => open(alias) }];
    // A credential's alias goes off with the credential.
    if (alias.purpose !== 'signup') {
      const next = alias.status === 'revoked';
      items.push({
        label: next ? 'Turn on' : 'Turn off',
        disabled: switching !== null,
        onSelect: () => void turn(alias, next),
      });
    }
    if (alias.purpose === 'feed')
      items.push({ label: 'Feeds settings', href: `${base}/feeds/settings` });
    return items;
  }

  function open(alias: MailAlias) {
    selection.push({ alias: alias.id });
  }
</script>

{#snippet cell(alias: MailAlias, col: DataTableColumn<MailAlias>)}
  {#if col.key === 'name'}
    <span class="name">
      <span class="name-text" title={aliasName(alias)}>{aliasName(alias)}</span>
      {#if alias.purpose === 'discard'}<Badge size="sm">Not kept</Badge>{/if}
      {#if alias.credential}<Badge size="sm">Credential</Badge>{/if}
      {#if alias.purpose === 'feed'}<Badge size="sm">Feeds</Badge>{/if}
    </span>
  {:else if col.key === 'address'}
    <span class="address">
      <span class="mono">{alias.alias}</span>
      <CopyButton
        text={alias.alias}
        label="Copy the address for {aliasName(alias)}"
        copiedLabel="Address copied"
      />
    </span>
  {:else if col.key === 'last'}
    <span class="muted">
      {#if alias.last_received_at}<Timestamp
          value={alias.last_received_at}
          format="relative"
        />{:else}No mail{/if}
    </span>
  {:else}
    <KebabMenu items={menu(alias)} ariaLabel="Actions for {aliasName(alias)}" />
  {/if}
{/snippet}

{#snippet table(rows: MailAlias[], label: string)}
  <DataTable
    {columns}
    {rows}
    {cell}
    {label}
    rowKey={(alias) => alias.id}
    onrowclick={open}
    bleed
    cards
  />
{/snippet}

{#if shown}
  <Card title="Aliases">
    {#snippet actions()}
      {#if list}
        <Button variant="pill" size="sm" onclick={() => (adding = true)}>+ New alias</Button>
      {/if}
    {/snippet}
    <LoadState scope="card" {loading} {error} hasData={!!list} onRetry={reload}>
      {#if list}
        {#if on.length}
          {@render table(on, 'Aliases')}
        {:else if off.length}
          <EmptyState size="sm">All your aliases are turned off.</EmptyState>
        {:else}
          <EmptyState size="sm"
            >No aliases yet. Make one to give out in place of your own address.</EmptyState
          >
        {/if}
        {#if sendAs === 'header' && on.length}
          <p class="caption">
            Mail sent as an alias still shows Istota's own address in its source.
          </p>
        {/if}
        {#if off.length}
          <Disclosure summary="Turned off ({off.length})">
            {@render table(off, 'Turned off aliases')}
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
  p {
    margin: 0;
  }
  .name,
  .address {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    min-width: 0;
  }
  .address {
    gap: var(--space-1);
    color: var(--text-muted);
  }
  .name-text {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-weight: var(--weight-medium);
    color: var(--text-primary);
  }
  :global(tr:has(> td.alias-cell)) {
    cursor: pointer;
  }
  /* No width of its own, so a long name is cut instead of widening the table. */
  :global(td.alias-name-cell) {
    max-width: 0;
  }
  /* On a phone the name has the first line, beside the menu, and the address and
     the date share the second. */
  @container (max-width: 40rem) {
    :global(td.alias-cell.alias-name-cell.cell-primary) {
      flex-basis: calc(100% - 3.25rem);
      max-width: none;
    }
    :global(td.alias-cell.alias-address-cell) {
      flex: 1 1 60%;
    }
    :global(td.alias-cell.alias-last-cell) {
      flex: 0 0 auto;
    }
  }
</style>
