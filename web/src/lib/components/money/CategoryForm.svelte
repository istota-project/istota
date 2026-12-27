<script lang="ts">
  import { untrack } from 'svelte';
  import { Alert, AutocompleteInput, Button, Field, FormModal, Input, Select } from '@minot/ui';
  import type { Category, CategoryInput, CategoryKind } from '$lib/money/api';
  import { KIND_OPTIONS, fieldError, suggestAccount } from '$lib/money/categories';

  /**
   * Add or edit one category.
   *
   * The account starts as a suggestion derived from kind, group and name, and
   * follows them until the user types in it; on an existing category it is the
   * stored account and never moves by itself. Each configured ledger gets a row
   * that is blank by default, blank meaning the default account. An override
   * stored for a ledger that is no longer configured is listed under Other
   * ledgers with a Remove, so nothing the category holds is hidden.
   *
   * A 400 naming a field is shown beside it and keeps the dialog open; any
   * other failure is the dialog's form error.
   */
  interface Props {
    category?: Category | null;
    /** Group names already in use, offered as suggestions. */
    groups: string[];
    /** Configured ledger names, as configured. */
    ledgers: string[];
    onSave: (input: CategoryInput) => Promise<void>;
    onCancel: () => void;
  }

  let { category = null, groups, ledgers, onSave, onCancel }: Props = $props();

  const isEdit = untrack(() => !!category);

  let open = $state(true);
  let name = $state(untrack(() => category?.name ?? ''));
  let group = $state(untrack(() => category?.group_name ?? ''));
  let kind = $state<CategoryKind>(untrack(() => category?.kind ?? 'expense'));
  let accountText = $state(untrack(() => category?.account ?? ''));
  let accountTouched = $state(isEdit);
  let errors: Record<string, string> = $state({});

  // Stored ledger keys are lowercased; the configured spelling is the label.
  const stored = untrack(() => ({ ...(category?.ledger_accounts ?? {}) }));
  const configuredKeys = $derived(ledgers.map((l) => l.toLowerCase()));
  let ledgerValues: Record<string, string> = $state(
    untrack(() =>
      Object.fromEntries(ledgers.map((l) => [l.toLowerCase(), stored[l.toLowerCase()] ?? ''])),
    ),
  );
  let orphans: Record<string, string> = $state(
    untrack(() => {
      const configured = new Set(ledgers.map((l) => l.toLowerCase()));
      return Object.fromEntries(Object.entries(stored).filter(([key]) => !configured.has(key)));
    }),
  );

  const suggestion = $derived(suggestAccount(kind, group, name));
  const account = $derived(accountTouched ? accountText : (suggestion ?? ''));
  const canSave = $derived(!!name.trim() && !!account.trim());

  function editAccount(e: Event) {
    accountText = (e.currentTarget as HTMLInputElement).value;
    accountTouched = true;
  }

  function editLedger(key: string, e: Event) {
    ledgerValues[key] = (e.currentTarget as HTMLInputElement).value;
  }

  function removeOrphan(key: string) {
    const next = { ...orphans };
    delete next[key];
    orphans = next;
  }

  function knownField(field: string): boolean {
    if (['name', 'group_name', 'kind', 'account'].includes(field)) return true;
    const key = field.startsWith('ledger_accounts.') ? field.slice('ledger_accounts.'.length) : '';
    return !!key && (configuredKeys.includes(key) || key in orphans);
  }

  async function submit() {
    errors = {};
    const ledgerAccounts: Record<string, string> = { ...orphans };
    for (const key of configuredKeys) {
      const value = (ledgerValues[key] ?? '').trim();
      if (value) ledgerAccounts[key] = value;
    }
    const input: CategoryInput = {
      name: name.trim(),
      group_name: group.trim(),
      kind,
      account: account.trim(),
      ledger_accounts: ledgerAccounts,
    };
    try {
      await onSave(input);
    } catch (e) {
      const refusal = fieldError(e);
      if (refusal && knownField(refusal.field)) {
        errors = { [refusal.field]: refusal.message };
        return false;
      }
      throw e;
    }
  }
</script>

<FormModal
  bind:open
  title={isEdit ? `Edit ${category?.label}` : 'Add category'}
  width="440px"
  canSubmit={canSave}
  onSubmit={submit}
  {onCancel}
>
  <div class="vstack" style:--vstack-gap="var(--space-2)">
    <Field label="Name" error={errors.name}>
      <Input bind:value={name} placeholder="Software" autocomplete="off" invalid={!!errors.name} />
    </Field>

    <Field
      label="Group"
      optional
      hint="Leave blank for a top-level category."
      error={errors.group_name}
    >
      <AutocompleteInput
        bind:value={group}
        options={groups}
        placeholder="Business"
        invalid={!!errors.group_name}
      />
    </Field>

    <Field label="Kind" error={errors.kind}>
      <Select
        value={kind}
        onValueChange={(v) => (kind = v as CategoryKind)}
        options={KIND_OPTIONS}
        fullWidth
        ariaLabel="Kind"
      />
    </Field>

    <Field
      label="Account"
      error={errors.account}
      description={isEdit
        ? 'New bookings use the new account. Entries already in a ledger keep theirs.'
        : kind === 'transfer'
          ? 'A transfer has no suggested account; name the one it books to.'
          : 'Suggested from the group and name. Edit it to book somewhere else.'}
    >
      <Input
        value={account}
        oninput={editAccount}
        placeholder={kind === 'transfer' ? 'Equity:Transfers' : 'Expenses:Business:Software'}
        monospace
        autocomplete="off"
        invalid={!!errors.account}
      />
    </Field>

    {#if ledgers.length > 0 || Object.keys(orphans).length > 0}
      <div class="ledger-section vstack" style:--vstack-gap="var(--space-2)">
        <p class="micro-label">Per-ledger accounts</p>
        <p class="caption">Blank books to the default account in that ledger.</p>
        {#each ledgers as ledger (ledger)}
          {@const key = ledger.toLowerCase()}
          <Field label={ledger} error={errors[`ledger_accounts.${key}`]}>
            <Input
              value={ledgerValues[key] ?? ''}
              oninput={(e) => editLedger(key, e)}
              placeholder={account || 'Default account'}
              monospace
              autocomplete="off"
              invalid={!!errors[`ledger_accounts.${key}`]}
            />
          </Field>
        {/each}
        {#if Object.keys(orphans).length > 0}
          <p class="micro-label">Other ledgers</p>
          <p class="caption">Kept for ledgers that are no longer configured.</p>
          <ul class="list-reset vstack" style:--vstack-gap="var(--space-1)">
            {#each Object.entries(orphans) as [key, value] (key)}
              <li class="orphan hstack">
                <span class="orphan-ledger">{key}</span>
                <code class="mono orphan-account truncate">{value}</code>
                <Button variant="secondary" size="sm" onclick={() => removeOrphan(key)}>
                  Remove
                </Button>
              </li>
            {/each}
          </ul>
          {#each Object.keys(orphans) as key (key)}
            {#if errors[`ledger_accounts.${key}`]}
              <Alert appearance="inline" variant="danger" role="alert">
                {key}: {errors[`ledger_accounts.${key}`]}
              </Alert>
            {/if}
          {/each}
        {/if}
      </div>
    {/if}
  </div>
</FormModal>

<style>
  .ledger-section {
    margin-top: var(--space-2);
  }

  .ledger-section p {
    margin: 0;
  }

  .orphan-ledger {
    min-width: 5rem;
    font-size: var(--text-sm);
  }

  .orphan-account {
    font-size: var(--text-xs);
    flex: 1 1 auto;
  }
</style>
