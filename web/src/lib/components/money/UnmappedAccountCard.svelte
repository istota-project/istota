<script lang="ts">
  import { AutocompleteInput, Button, Card, Disclosure, Field, Input, Select } from '@minot/ui';
  import { notifySuccess } from '@minot/ui/stores/notices';
  import { createImportAccount, type ImportAccount, type UnmappedAccount } from '$lib/money/api';
  import { fieldError } from '$lib/money/categories';
  import { sourceLabel } from '$lib/money/importSources';

  /**
   * One account the export names that no import account maps yet. Saving
   * writes the import account at once, so the preview can be read again with
   * the account's rows in it; "Don't import" writes it switched off, and later
   * exports leave its rows out. "Replaces" ends another import account on
   * this one's start date in the same write, so a card that takes over from a
   * Monarch account is imported by one source at a time.
   *
   * The Import page shows one per account a file names; Review shows one per
   * Monarch account the sync stored rows from before it was mapped.
   */
  interface Props {
    account: UnmappedAccount;
    /** The batch's importer source. */
    source: string;
    /** The ledger that takes everything; its account is the one asked for first. */
    household: string;
    /** The other unarchived ledgers, offered behind More. */
    otherLedgers: string[];
    /** Account names for the household picker. */
    accountOptions: string[];
    /** The import accounts there are, offered under Replaces. */
    importAccounts?: ImportAccount[];
    /** The source's name for the account, where `source_account` is an id (Monarch). */
    name?: string;
    onMapped: () => void | Promise<void>;
  }

  let {
    account,
    source,
    household,
    otherLedgers,
    accountOptions,
    importAccounts = [],
    name = '',
    onMapped,
  }: Props = $props();

  const NOTICE = { key: 'money:import-account-mapped' };

  let label = $state('');
  let householdAccount = $state('');
  let overrides: Record<string, string> = $state({});
  let startsOn = $state('');
  let monarchAccount = $state('');
  let replaces = $state('');
  let errors: Record<string, string> = $state({});
  let saving = $state(false);

  function errorKey(field: string): string {
    return field.startsWith('ledgers.') ? field : (field.split('.').pop() ?? field);
  }

  async function write(enabled: boolean) {
    errors = {};
    const ledgers: Record<string, string> = {};
    if (enabled) {
      if (householdAccount.trim()) ledgers[household] = householdAccount.trim();
      for (const [ledger, value] of Object.entries(overrides)) {
        if (value.trim()) ledgers[ledger] = value.trim();
      }
    }
    saving = true;
    try {
      await createImportAccount({
        source,
        source_account: account.source_account,
        label: label.trim() || name,
        enabled,
        ...(enabled
          ? {
              ledgers,
              starts_on: startsOn || null,
              monarch_account: monarchAccount.trim(),
              ...(replaces ? { replaces: Number(replaces) } : {}),
            }
          : {}),
      });
    } catch (e) {
      const refusal = fieldError(e);
      if (refusal) {
        errors = { [errorKey(refusal.field)]: refusal.message };
        return;
      }
      errors = { form: e instanceof Error ? e.message : 'Could not save the mapping' };
      return;
    } finally {
      saving = false;
    }
    notifySuccess(
      enabled ? `Mapped ${label.trim() || title}` : `${label.trim() || title} will not be imported`,
      NOTICE,
    );
    await onMapped();
  }

  function formatDate(iso: string): string {
    const d = new Date(`${iso}T00:00:00`);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  }

  const title = $derived(name || account.source_account);
  const description = $derived(
    `${account.rows} ${account.rows === 1 ? 'row' : 'rows'}, ${formatDate(account.first_date)} to ${formatDate(account.last_date)}`,
  );
  const replaceOptions = $derived([
    { value: '', label: 'None' },
    ...importAccounts.map((a) => ({
      value: String(a.id),
      label: a.label || a.source_account,
      description: sourceLabel(a.source),
    })),
  ]);
</script>

<Card variant="inset" padding="sm" {title} {description} level={3}>
  <div class="vstack" style:--vstack-gap="var(--space-2)">
    <Field label="Label" optional error={errors.label}>
      <Input
        bind:value={label}
        autocomplete="off"
        placeholder={name || undefined}
        invalid={!!errors.label}
      />
    </Field>
    <Field
      label="Account in {household}"
      error={errors[`ledgers.${household}`] ?? errors.ledgers}
      description="What this account's rows book against, such as the card's liability account."
    >
      <AutocompleteInput
        bind:value={householdAccount}
        options={accountOptions}
        monospace
        placeholder="Liabilities:Card"
        invalid={!!(errors[`ledgers.${household}`] ?? errors.ledgers)}
      />
    </Field>
    <Field
      label="Starts on"
      optional
      error={errors.starts_on}
      description="Rows dated before it are not imported, such as the months Monarch already booked."
    >
      <Input type="date" bind:value={startsOn} invalid={!!errors.starts_on} />
    </Field>
    {#if importAccounts.length > 0}
      <Field
        label="Replaces"
        optional
        error={errors.replaces}
        description="Ends the chosen account on this one's start date, so one source imports the account at a time. Needs a start date."
      >
        <Select bind:value={replaces} options={replaceOptions} fullWidth />
      </Field>
    {/if}
    <Disclosure summary="More">
      <div class="vstack more" style:--vstack-gap="var(--space-2)">
        {#each otherLedgers as ledger (ledger)}
          <Field
            label="Account in {ledger}"
            optional
            error={errors[`ledgers.${ledger}`]}
            description="Blank uses that ledger's default contra."
          >
            <Input
              value={overrides[ledger] ?? ''}
              oninput={(e) => (overrides[ledger] = e.currentTarget.value)}
              monospace
              autocomplete="off"
              invalid={!!errors[`ledgers.${ledger}`]}
            />
          </Field>
        {/each}
        <Field
          label="Replaces Monarch account"
          optional
          error={errors.monarch_account}
          description="Monarch stops booking this account from the start date."
        >
          <Input
            bind:value={monarchAccount}
            autocomplete="off"
            invalid={!!errors.monarch_account}
          />
        </Field>
      </div>
    </Disclosure>
    {#if errors.form || errors.source_account}
      <div class="form-error">{errors.form ?? errors.source_account}</div>
    {/if}
    <div class="hstack wrap actions">
      <Button
        variant="primary"
        size="sm"
        loading={saving}
        disabled={!householdAccount.trim()}
        onclick={() => write(true)}>Save mapping</Button
      >
      <Button variant="secondary" size="sm" disabled={saving} onclick={() => write(false)}
        >Don't import this account</Button
      >
    </div>
  </div>
</Card>

<style>
  .more {
    padding-top: var(--space-2);
  }

  .actions {
    justify-content: flex-end;
  }
</style>
