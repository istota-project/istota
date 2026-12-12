<script lang="ts">
  import { AutocompleteInput, Button, Card, Disclosure, Field, Input } from '@minot/ui';
  import { notifySuccess } from '@minot/ui/stores/notices';
  import { createImportAccount, type UnmappedAccount } from '$lib/money/api';
  import { fieldError } from '$lib/money/categories';

  /**
   * One account the export names that no import account maps yet. Saving
   * writes the import account at once, so the preview can be read again with
   * the account's rows in it; "Don't import" writes it switched off, and later
   * exports leave its rows out.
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
    onMapped: () => void | Promise<void>;
  }

  let { account, source, household, otherLedgers, accountOptions, onMapped }: Props = $props();

  const NOTICE = { key: 'money:import-account-mapped' };

  let label = $state('');
  let householdAccount = $state('');
  let overrides: Record<string, string> = $state({});
  let startsOn = $state('');
  let monarchAccount = $state('');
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
        label: label.trim(),
        enabled,
        ...(enabled
          ? { ledgers, starts_on: startsOn || null, monarch_account: monarchAccount.trim() }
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
      enabled
        ? `Mapped ${label.trim() || account.source_account}`
        : `${label.trim() || account.source_account} will not be imported`,
      NOTICE,
    );
    await onMapped();
  }

  function formatDate(iso: string): string {
    const d = new Date(`${iso}T00:00:00`);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  }

  const description = $derived(
    `${account.rows} ${account.rows === 1 ? 'row' : 'rows'}, ${formatDate(account.first_date)} to ${formatDate(account.last_date)}`,
  );
</script>

<Card variant="inset" padding="sm" title={account.source_account} {description} level={3}>
  <div class="vstack" style:--vstack-gap="var(--space-2)">
    <Field label="Label" optional error={errors.label}>
      <Input bind:value={label} autocomplete="off" invalid={!!errors.label} />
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
