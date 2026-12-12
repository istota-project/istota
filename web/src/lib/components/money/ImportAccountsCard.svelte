<script lang="ts">
  import { onMount } from 'svelte';
  import {
    Badge,
    Button,
    Card,
    Checkbox,
    ConfirmDialog,
    EmptyState,
    Field,
    FormModal,
    Input,
    KebabMenu,
    LoadState,
    Select,
    type KebabItem,
  } from '@minot/ui';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import {
    createImportAccount,
    deleteImportAccount,
    getImportAccounts,
    getLedgerSettings,
    updateImportAccount,
    type ImportAccount,
    type ImportAccountInput,
    type LedgerSettingsRow,
  } from '$lib/money/api';
  import { fieldError } from '$lib/money/categories';
  import { IMPORT_SOURCES, sourceLabel } from '$lib/money/importSources';

  /**
   * The accounts a transaction export names, each mapped to the account its
   * rows book against in every ledger that takes them.
   *
   * The source account is the export's own string and is matched exactly. A
   * ledger with no account here falls back to its route's default contra. The
   * start date and the Monarch account are the cutover: rows before the date
   * are not imported, and Monarch stops booking that account from it.
   */

  const NOTICE = { key: 'money:import-accounts' };

  let accounts: ImportAccount[] = $state([]);
  let ledgers: LedgerSettingsRow[] = $state([]);
  let loaded = $state(false);
  let loadError = $state('');

  const activeLedgers = $derived(ledgers.filter((l) => l.archived_at === null));

  async function load() {
    try {
      const [resp, settings] = await Promise.all([getImportAccounts(), getLedgerSettings()]);
      accounts = resp.import_accounts;
      ledgers = settings.ledgers;
      loadError = '';
    } catch (e) {
      loadError = e instanceof Error ? e.message : 'Failed to load import accounts';
    } finally {
      loaded = true;
    }
  }

  onMount(load);

  interface Form {
    source: string;
    source_account: string;
    label: string;
    starts_on: string;
    monarch_account: string;
    enabled: boolean;
    ledgers: Record<string, string>;
  }

  // `undefined` closed, `null` adding, an account editing it.
  let editing = $state<ImportAccount | null | undefined>(undefined);
  let editOpen = $state(false);
  let errors: Record<string, string> = $state({});
  let form: Form = $state(emptyForm());

  function emptyForm(): Form {
    return {
      source: IMPORT_SOURCES[0].value,
      source_account: '',
      label: '',
      starts_on: '',
      monarch_account: '',
      enabled: true,
      ledgers: {},
    };
  }

  /** Every ledger the form shows: the unarchived ones, then any the account still names. */
  const formLedgers = $derived.by(() => {
    const names = activeLedgers.map((l) => l.name.toLowerCase());
    for (const name of Object.keys(form.ledgers)) if (!names.includes(name)) names.push(name);
    return names;
  });

  function startAdd() {
    errors = {};
    form = emptyForm();
    editing = null;
    editOpen = true;
  }

  function startEdit(account: ImportAccount) {
    errors = {};
    form = {
      source: account.source,
      source_account: account.source_account,
      label: account.label,
      starts_on: account.starts_on ?? '',
      monarch_account: account.monarch_account,
      enabled: account.enabled,
      ledgers: { ...account.ledgers },
    };
    editing = account;
    editOpen = true;
  }

  function cleanLedgers(map: Record<string, string>): Record<string, string> {
    const out: Record<string, string> = {};
    for (const [ledger, account] of Object.entries(map)) {
      if (account.trim()) out[ledger] = account.trim();
    }
    return out;
  }

  function sameMap(a: Record<string, string>, b: Record<string, string>): boolean {
    const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
    return [...keys].every((k) => a[k] === b[k]);
  }

  /** A 400's field, with `ledgers.<name>` kept whole so it lands on that ledger's input. */
  function errorKey(field: string): string {
    return field.startsWith('ledgers.') ? field : (field.split('.').pop() ?? field);
  }

  async function save() {
    errors = {};
    const account = editing;
    const ledgerMap = cleanLedgers(form.ledgers);
    try {
      if (account === null) {
        await createImportAccount({
          source: form.source,
          source_account: form.source_account,
          label: form.label.trim(),
          starts_on: form.starts_on || null,
          monarch_account: form.monarch_account.trim(),
          enabled: form.enabled,
          ledgers: ledgerMap,
        });
      } else if (account) {
        const patch: ImportAccountInput = {};
        if (form.source_account !== account.source_account) {
          patch.source_account = form.source_account;
        }
        if (form.label.trim() !== account.label) patch.label = form.label.trim();
        if ((form.starts_on || null) !== account.starts_on)
          patch.starts_on = form.starts_on || null;
        if (form.monarch_account.trim() !== account.monarch_account) {
          patch.monarch_account = form.monarch_account.trim();
        }
        if (form.enabled !== account.enabled) patch.enabled = form.enabled;
        if (!sameMap(ledgerMap, account.ledgers)) patch.ledgers = ledgerMap;
        if (Object.keys(patch).length > 0) await updateImportAccount(account.id, patch);
      }
    } catch (e) {
      const refusal = fieldError(e);
      if (refusal) {
        errors = { [errorKey(refusal.field)]: refusal.message };
        return false;
      }
      throw e;
    }
    notifySuccess(account ? 'Saved the import account' : 'Added the import account', NOTICE);
    editing = undefined;
    await load();
  }

  const confirmDelete = createConfirm<ImportAccount>();

  async function remove() {
    const account = confirmDelete.target;
    if (!account) return;
    try {
      await deleteImportAccount(account.id);
      notifySuccess('Deleted the import account', NOTICE);
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Delete failed', NOTICE);
    }
    await load();
  }

  function menu(account: ImportAccount): KebabItem[] {
    return [
      { label: 'Edit', onSelect: () => startEdit(account) },
      { label: 'Delete', danger: true, onSelect: () => confirmDelete.ask(account) },
    ];
  }

  function title(account: ImportAccount): string {
    return account.label || account.source_account;
  }
</script>

<Card
  title="Import accounts"
  description="The accounts in a transaction export, each mapped to what its rows book against in each ledger. A ledger with no account here uses its default contra."
>
  {#snippet actions()}
    <Button variant="primary" size="sm" onclick={startAdd} disabled={!loaded}>Add account</Button>
  {/snippet}
  <LoadState scope="card" loading={!loaded} error={loadError} onRetry={load}>
    {#if accounts.length === 0}
      <EmptyState size="sm"
        >No import accounts yet. An import asks for each new account it finds.</EmptyState
      >
    {:else}
      <ul class="divided-list">
        {#each accounts as account (account.id)}
          <li class="account-row">
            <div class="account-head">
              <div class="hstack wrap">
                <h3 class="title-card account-name">{title(account)}</h3>
                {#if !account.enabled}<Badge size="sm" variant="neutral">Not imported</Badge>{/if}
              </div>
              <KebabMenu items={menu(account)} ariaLabel="Actions for {title(account)}" />
            </div>
            <dl class="kv account-facts">
              <dt>Source account</dt>
              <dd class="mono">{account.source_account}</dd>
              <dt>Source</dt>
              <dd>{sourceLabel(account.source)}</dd>
              {#each Object.entries(account.ledgers) as [ledger, contra] (ledger)}
                <dt>{ledger}</dt>
                <dd>
                  <code class="code-chip">{contra}</code>
                  {#if account.missing_ledgers.includes(ledger)}
                    <Badge size="sm" variant="warn">No such ledger</Badge>
                  {/if}
                </dd>
              {/each}
              <dt>Starts on</dt>
              <dd>
                {#if account.starts_on}{account.starts_on}{:else}<span class="muted"
                    >every date</span
                  >{/if}
              </dd>
              {#if account.monarch_account}
                <dt>Replaces in Monarch</dt>
                <dd>{account.monarch_account}</dd>
              {/if}
            </dl>
          </li>
        {/each}
      </ul>
    {/if}
  </LoadState>
</Card>

{#if editing !== undefined}
  <FormModal
    bind:open={editOpen}
    title={editing ? `Edit ${title(editing)}` : 'Add import account'}
    width="480px"
    submitLabel={editing ? undefined : 'Add account'}
    canSubmit={!!form.source_account.trim()}
    onSubmit={save}
    onCancel={() => (editing = undefined)}
  >
    <div class="vstack" style:--vstack-gap="var(--space-2)">
      {#if !editing}
        <Field label="Source" error={errors.source}>
          <Select bind:value={form.source} options={IMPORT_SOURCES} fullWidth />
        </Field>
      {/if}
      <Field
        label="Source account"
        error={errors.source_account}
        description="Exactly as the export writes it."
      >
        <Input
          bind:value={form.source_account}
          monospace
          autocomplete="off"
          invalid={!!errors.source_account}
        />
      </Field>
      <Field label="Label" optional error={errors.label}>
        <Input bind:value={form.label} autocomplete="off" invalid={!!errors.label} />
      </Field>
      {#each formLedgers as ledger (ledger)}
        <Field label="Account in {ledger}" optional error={errors[`ledgers.${ledger}`]}>
          <Input
            value={form.ledgers[ledger] ?? ''}
            oninput={(e) => (form.ledgers[ledger] = e.currentTarget.value)}
            monospace
            autocomplete="off"
            placeholder="Liabilities:Card"
            invalid={!!errors[`ledgers.${ledger}`]}
          />
        </Field>
      {/each}
      <Field
        label="Starts on"
        optional
        error={errors.starts_on}
        description="Rows dated before it are not imported."
      >
        <Input type="date" bind:value={form.starts_on} invalid={!!errors.starts_on} />
      </Field>
      <Field
        label="Replaces Monarch account"
        optional
        error={errors.monarch_account}
        description="Monarch stops booking this account from the start date."
      >
        <Input
          bind:value={form.monarch_account}
          autocomplete="off"
          invalid={!!errors.monarch_account}
        />
      </Field>
      <Checkbox bind:checked={form.enabled} label="Import this account's rows" />
    </div>
  </FormModal>
{/if}

<ConfirmDialog
  bind:open={confirmDelete.open}
  title="Delete import account"
  message="Are you sure you want to delete the import account {confirmDelete.target
    ? title(confirmDelete.target)
    : ''}? Transactions already imported stay. The next import asks for this account again."
  confirmLabel="Delete"
  confirmVariant="danger"
  onConfirm={remove}
/>

<style>
  .account-row {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }

  .account-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .account-name {
    margin: 0;
  }

  .account-facts {
    font-size: var(--text-sm);
  }
</style>
