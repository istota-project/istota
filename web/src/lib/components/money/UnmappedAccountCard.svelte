<script lang="ts">
  import {
    Alert,
    AutocompleteInput,
    Badge,
    Button,
    Card,
    Disclosure,
    Field,
    Input,
    Select,
  } from '@minot/ui';
  import { notifySuccess } from '@minot/ui/stores/notices';
  import { createImportAccount, type ImportAccount, type UnmappedAccount } from '$lib/money/api';
  import { fieldError } from '$lib/money/categories';
  import { sameAccountElsewhere } from '$lib/money/importAccounts';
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
  const lookalikes = $derived(
    sameAccountElsewhere(account, source, importAccounts, household).slice(0, 2),
  );

  /** Books to the look-alike's account and takes over from it on this account's first date. */
  function useLookalike(match: ImportAccount) {
    householdAccount = match.ledgers[household] ?? '';
    replaces = String(match.id);
    if (!startsOn) startsOn = account.first_date;
    errors = {};
  }

  const replaceOptions = $derived([
    { value: '', label: 'None' },
    ...importAccounts.map((a) => ({
      value: String(a.id),
      label: a.label || a.source_account,
      description: sourceLabel(a.source),
    })),
  ]);
</script>

<div class="unmapped-account">
  <Card variant="inset" padding="sm" {title} {description} level={3}>
    {#snippet status()}
      <Badge size="sm" variant="neutral" tone="subtle">{sourceLabel(source)}</Badge>
    {/snippet}
    <div class="vstack body">
      {#each lookalikes as match (match.id)}
        <Alert appearance="inline" variant="info">
          This looks like <strong>{match.label || match.source_account}</strong>, which {sourceLabel(
            match.source,
          )} imports into <span class="mono">{match.ledgers[household]}</span>.
          {#snippet actions()}
            <Button variant="secondary" size="sm" onclick={() => useLookalike(match)}
              >Use its account</Button
            >
          {/snippet}
        </Alert>
      {/each}
      <ul class="list-reset divided-list">
        <li>
          <Field
            label="Account in {household}"
            layout="inline"
            wide
            error={errors[`ledgers.${household}`] ?? errors.ledgers}
            description="Where its rows book, such as Liabilities:Card."
          >
            <AutocompleteInput
              bind:value={householdAccount}
              options={accountOptions}
              monospace
              invalid={!!(errors[`ledgers.${household}`] ?? errors.ledgers)}
            />
          </Field>
        </li>
        <li>
          <Field
            label="Starts on"
            layout="inline"
            optional
            error={errors.starts_on}
            description="Rows dated before it are not imported."
          >
            <Input type="date" bind:value={startsOn} invalid={!!errors.starts_on} />
          </Field>
        </li>
        {#if importAccounts.length > 0}
          <li>
            <Field
              label="Replaces"
              layout="inline"
              optional
              error={errors.replaces}
              description="Ends that import account on the start date."
            >
              <Select bind:value={replaces} options={replaceOptions} fullWidth />
            </Field>
          </li>
        {/if}
      </ul>
      <Disclosure summary="More">
        <ul class="list-reset divided-list more">
          <li>
            <Field label="Label" layout="inline" optional error={errors.label}>
              <Input
                bind:value={label}
                autocomplete="off"
                placeholder={name || undefined}
                invalid={!!errors.label}
              />
            </Field>
          </li>
          {#each otherLedgers as ledger (ledger)}
            <li>
              <Field
                label="Account in {ledger}"
                layout="inline"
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
            </li>
          {/each}
          <li>
            <Field
              label="Replaces Monarch account"
              layout="inline"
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
          </li>
        </ul>
      </Disclosure>
      {#if errors.form || errors.source_account}
        <div class="form-error">{errors.form ?? errors.source_account}</div>
      {/if}
      <div class="form-actions">
        <Button variant="secondary" size="sm" disabled={saving} onclick={() => write(false)}
          >Don't import this account</Button
        >
        <Button
          variant="primary"
          size="sm"
          loading={saving}
          disabled={!householdAccount.trim()}
          onclick={() => write(true)}>Save mapping</Button
        >
      </div>
    </div>
  </Card>
</div>

<style>
  .body {
    --vstack-gap: var(--space-3);
  }

  .more {
    padding-top: var(--space-2);
  }

  /* Both pages draw this inside a card of their own. On a phone a second
     border and inset would put the fields two steps in on a narrow screen,
     so the outer card's padding is the only inset, and a rule parts one
     account from the next. */
  @media (max-width: 640px) {
    .unmapped-account > :global(.ui-card) {
      padding: 0;
      border: 0;
      border-radius: 0;
      background: none;
    }

    /* Global: the two are separate instances, which scoping cannot see. */
    :global(.unmapped-account + .unmapped-account) {
      padding-top: var(--space-3);
      border-top: 1px solid var(--border-subtle);
    }
  }
</style>
