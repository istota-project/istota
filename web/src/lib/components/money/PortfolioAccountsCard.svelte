<script lang="ts">
  import { onMount } from 'svelte';
  import {
    Badge,
    Card,
    Checkbox,
    DataTable,
    EmptyState,
    Field,
    FormModal,
    Input,
    KebabMenu,
    LoadState,
    type DataTableColumn,
    type KebabItem,
  } from '@minot/ui';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import {
    getPortfolioAccounts,
    patchPortfolioAccount,
    type PortfolioAccount,
  } from '$lib/money/api';

  // The account registry: rows are auto-created by imports; group, type and
  // the excluded flag are user-owned thereafter. A group is any label worth
  // filtering by: an owner, a purpose, a household. Excluded accounts stay
  // imported but drop out of every summary, chart and total, reversibly.

  const NOTICE = { key: 'portfolio:account-save' };

  let accounts: PortfolioAccount[] = $state([]);
  let loaded = $state(false);
  let loadError = $state('');

  let editing: PortfolioAccount | null = $state(null);
  let formOpen = $state(false);
  let group = $state('');
  let accountType = $state('');
  let excluded = $state(false);

  // Free text with the common values as suggestions: a new category is a
  // typed value, not a migration.
  const TYPE_SUGGESTIONS = ['retirement', 'trading', 'cash', 'taxable'];
  const groupSuggestions = $derived(
    [...new Set(accounts.map((a) => a.group.trim()).filter(Boolean))].sort(),
  );

  const columns: DataTableColumn<PortfolioAccount>[] = [
    { key: 'account', label: 'Account', value: (a) => a.account_name, primary: true, grow: true },
    { key: 'group', label: 'Group', value: (a) => a.group, width: '12rem', cardHidden: true },
    { key: 'type', label: 'Type', value: (a) => a.account_type, width: '12rem', cardHidden: true },
    {
      key: 'actions',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ];

  async function load() {
    try {
      const resp = await getPortfolioAccounts();
      accounts = resp.accounts;
      loadError = '';
    } catch (e) {
      loadError = e instanceof Error ? e.message : 'Failed to load portfolio accounts';
    } finally {
      loaded = true;
    }
  }

  onMount(load);

  function openForm(account: PortfolioAccount) {
    editing = account;
    group = account.group;
    accountType = account.account_type;
    excluded = account.excluded;
    formOpen = true;
  }

  async function patch(
    account: PortfolioAccount,
    fields: { group: string; account_type: string; excluded: boolean },
  ) {
    const resp = await patchPortfolioAccount(account.id, fields);
    accounts = accounts.map((a) => (a.id === account.id ? resp.account : a));
  }

  async function save() {
    if (!editing) return;
    const name = editing.account_name;
    await patch(editing, { group: group.trim(), account_type: accountType.trim(), excluded });
    formOpen = false;
    editing = null;
    notifySuccess(`Saved ${name}`, NOTICE);
  }

  async function toggleExcluded(account: PortfolioAccount) {
    const next = !account.excluded;
    try {
      await patch(account, {
        group: account.group,
        account_type: account.account_type,
        excluded: next,
      });
      notifySuccess(`${next ? 'Excluded' : 'Included'} ${account.account_name}`, NOTICE);
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Save failed', NOTICE);
    }
  }

  const menu = (account: PortfolioAccount): KebabItem[] => [
    { label: 'Edit', onSelect: () => openForm(account) },
    {
      label: account.excluded ? 'Include' : 'Exclude',
      onSelect: () => toggleExcluded(account),
    },
  ];
</script>

{#snippet cell(account: PortfolioAccount, col: DataTableColumn<PortfolioAccount>)}
  {#if col.key === 'account'}
    <span class="hstack wrap">
      <span class="title-card">{account.account_name}</span>
      {#if account.excluded}<Badge size="sm" variant="neutral">Excluded</Badge>{/if}
    </span>
    {#if account.account_number}<p class="caption mono">{account.account_number}</p>{/if}
    {#if account.group || account.account_type}
      <p class="caption card-only">
        {[account.group, account.account_type].filter(Boolean).join(' · ')}
      </p>
    {/if}
  {:else if col.key === 'actions'}
    <KebabMenu items={menu(account)} ariaLabel="Actions for {account.account_name}" />
  {:else}
    <span class="muted">{col.value(account) || '—'}</span>
  {/if}
{/snippet}

<Card
  title="Portfolio accounts ({accounts.length})"
  description="Group and type drive the Portfolio filters. A group is any label worth filtering by, such as an owner or a purpose. An excluded account stays imported but is left out of every chart and total."
>
  <LoadState
    scope="card"
    loading={!loaded}
    error={loadError}
    onRetry={load}
    empty={accounts.length === 0}
  >
    {#snippet emptyState()}
      <EmptyState size="sm"
        >No portfolio accounts yet. They appear with the first positions import.</EmptyState
      >
    {/snippet}
    <DataTable
      {columns}
      rows={accounts}
      {cell}
      rowKey={(a) => a.id}
      label="Portfolio accounts"
      bleed
      cards
    />
  </LoadState>
</Card>

{#if editing}
  <FormModal
    bind:open={formOpen}
    title="Edit {editing.account_name}"
    width="420px"
    onSubmit={save}
    onCancel={() => (editing = null)}
  >
    <div class="vstack">
      <Field label="Group" optional>
        <Input bind:value={group} list="portfolio-account-groups" autocomplete="off" />
      </Field>
      <Field label="Type" optional>
        <Input
          bind:value={accountType}
          placeholder="taxable"
          list="portfolio-account-types"
          autocomplete="off"
        />
      </Field>
      <Checkbox bind:checked={excluded} label="Leave out of every chart and total" />
    </div>
    <datalist id="portfolio-account-types">
      {#each TYPE_SUGGESTIONS as t (t)}<option value={t}></option>{/each}
    </datalist>
    <datalist id="portfolio-account-groups">
      {#each groupSuggestions as g (g)}<option value={g}></option>{/each}
    </datalist>
  </FormModal>
{/if}

<style></style>
