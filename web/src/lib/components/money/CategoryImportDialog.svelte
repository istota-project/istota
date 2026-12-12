<script lang="ts">
  import { onDestroy, onMount, untrack } from 'svelte';
  import { latest } from '@minot/ui/ui/latest';
  import { Alert, Checkbox, EmptyState, Field, FormModal, Select } from '@minot/ui';
  import {
    getAccounts,
    importCategoriesFromAccounts,
    type Category,
    type CategoryImportSkip,
  } from '$lib/money/api';
  import {
    KIND_LABELS,
    categoryLabel,
    deriveFromAccount,
    fieldError,
    importCandidates,
    ledgerOptions,
  } from '$lib/money/categories';

  /**
   * Categories for a ledger's existing chart of accounts.
   *
   * Offers every open `Expenses:*` and `Income:*` account of the chosen ledger
   * that no category books to, all ticked. The name, group and kind shown are
   * the derivation the server applies on import, so the preview is what lands.
   */
  interface Props {
    ledgers: string[];
    categories: Category[];
    onImported: (result: { created: Category[]; skipped: CategoryImportSkip[] }) => void;
    onCancel: () => void;
  }

  let { ledgers, categories, onImported, onCancel }: Props = $props();

  let open = $state(true);
  let ledger = $state(untrack(() => ledgers[0] ?? ''));
  let candidates: string[] = $state([]);
  let picked: Record<string, boolean> = $state({});
  let loading = $state(false);
  let loadError = $state('');
  let rowErrors: Record<string, string> = $state({});

  const loads = latest();
  const selected = $derived(candidates.filter((a) => picked[a]));
  const allPicked = $derived(candidates.length > 0 && selected.length === candidates.length);
  const somePicked = $derived(selected.length > 0 && !allPicked);

  async function load() {
    const current = loads.next();
    rowErrors = {};
    if (!ledger) {
      candidates = [];
      return;
    }
    loading = true;
    loadError = '';
    try {
      const resp = await getAccounts({ ledger });
      if (!current()) return;
      candidates = importCandidates(resp.accounts, categories);
      picked = Object.fromEntries(candidates.map((a) => [a, true]));
    } catch (e) {
      if (!current()) return;
      candidates = [];
      loadError = e instanceof Error ? e.message : 'Failed to load the ledger accounts';
    } finally {
      if (current()) loading = false;
    }
  }

  onMount(load);
  onDestroy(() => loads.dispose());

  function pickLedger(next: string) {
    ledger = next;
    load();
  }

  function pickAll(checked: boolean) {
    picked = Object.fromEntries(candidates.map((a) => [a, checked]));
  }

  function preview(account: string): string {
    const { group, name, kind } = deriveFromAccount(account);
    return `${categoryLabel(group, name)} · ${KIND_LABELS[kind]}`;
  }

  async function submit() {
    rowErrors = {};
    const accounts = selected;
    try {
      const result = await importCategoriesFromAccounts(ledger, accounts);
      onImported({ created: result.created, skipped: result.skipped });
    } catch (e) {
      // `accounts[i]` names the account the server refused (one not open in
      // this ledger); put the message on that row.
      const refusal = fieldError(e);
      const index = refusal ? /^accounts\[(\d+)\]$/.exec(refusal.field)?.[1] : undefined;
      if (refusal && index !== undefined && accounts[Number(index)]) {
        rowErrors = { [accounts[Number(index)]]: refusal.message };
        return false;
      }
      throw e;
    }
  }
</script>

<FormModal
  bind:open
  title="Import from ledger accounts"
  description="One category per account, named and typed from the account."
  width="520px"
  submitLabel={selected.length === 1 ? 'Import 1 category' : `Import ${selected.length} categories`}
  busyLabel="Importing…"
  canSubmit={!loading && selected.length > 0}
  onSubmit={submit}
  {onCancel}
>
  <div class="vstack" style:--vstack-gap="var(--space-3)">
    {#if ledgers.length > 1}
      <Field label="Ledger">
        <Select
          value={ledger}
          onValueChange={pickLedger}
          options={ledgerOptions(ledgers)}
          fullWidth
          ariaLabel="Ledger"
        />
      </Field>
    {/if}

    {#if loading}
      <p class="caption">Loading…</p>
    {:else if loadError}
      <Alert appearance="inline" variant="danger" role="alert">{loadError}</Alert>
    {:else if !ledger}
      <EmptyState size="sm">No ledger is configured.</EmptyState>
    {:else if candidates.length === 0}
      <EmptyState size="sm">
        Every Expenses and Income account in this ledger already has a category.
      </EmptyState>
    {:else}
      <Checkbox
        checked={allPicked}
        indeterminate={somePicked}
        label="All accounts"
        tone="muted"
        onchange={pickAll}
      />
      <ul class="import-list list-reset divided-list">
        {#each candidates as account (account)}
          <li>
            <Checkbox
              checked={picked[account]}
              onchange={(v) => (picked[account] = v)}
              ariaLabel={account}
            >
              {#snippet label()}
                <span class="import-account mono">{account}</span>
              {/snippet}
            </Checkbox>
            <p class="caption import-preview">{preview(account)}</p>
            {#if rowErrors[account]}
              <Alert appearance="inline" variant="danger" role="alert">{rowErrors[account]}</Alert>
            {/if}
          </li>
        {/each}
      </ul>
    {/if}
  </div>
</FormModal>

<style>
  .import-list {
    max-height: 22rem;
    overflow-y: auto;
  }

  .import-account {
    font-size: var(--text-sm);
    overflow-wrap: anywhere;
  }

  .import-preview {
    margin: 0;
    padding-left: var(--space-6);
  }
</style>
