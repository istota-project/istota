<script lang="ts">
  import { onMount } from 'svelte';
  import {
    Alert,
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
    getTags,
    updateImportAccount,
    type ImportAccount,
    type ImportAccountInput,
    type LedgerSettingsRow,
    type SourceOverlap,
    type SourceOverlapSide,
    type Tag,
  } from '$lib/money/api';
  import { fieldError, tagColor } from '$lib/money/categories';
  import { tagRouting } from '$lib/money/importAccounts';
  import { IMPORT_SOURCES, sourceLabel } from '$lib/money/importSources';
  import TagPicker from './TagPicker.svelte';
  import AccountName from './AccountName.svelte';

  /**
   * The accounts a transaction export or the Monarch sync names, each mapped
   * to the account its rows book against in every ledger that takes them.
   *
   * The source account is the source's own string (a Monarch account's id)
   * and is matched exactly. A ledger with no account here falls back to its
   * route's default contra. The start and end dates bound what imports, so
   * one source covers a real account at a time; "Replaces" ends another
   * account on this one's start date in the same write. "Tag every row" is a
   * rule on the account adding those tags, kept in the Rules list like any
   * other; the form says which ledgers the tags book into, and which tag no
   * ledger takes. Two sources on one household account over the same dates
   * are a notice, not a refusal.
   */

  const NOTICE = { key: 'money:import-accounts' };

  let accounts: ImportAccount[] = $state([]);
  let overlaps: SourceOverlap[] = $state([]);
  let ledgers: LedgerSettingsRow[] = $state([]);
  let tags: Tag[] = $state([]);
  let loaded = $state(false);
  let loadError = $state('');

  const activeLedgers = $derived(ledgers.filter((l) => l.archived_at === null));

  async function load() {
    try {
      const [resp, settings, tagList] = await Promise.all([
        getImportAccounts(),
        getLedgerSettings(),
        // Suggestions only; a name can still be typed.
        getTags().catch(() => ({ tags: [] as Tag[] })),
      ]);
      accounts = resp.import_accounts;
      overlaps = resp.overlaps ?? [];
      ledgers = settings.ledgers;
      tags = tagList.tags;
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
    ends_on: string;
    monarch_account: string;
    enabled: boolean;
    /** A standard CSV account's one currency, '' for each row's own. */
    currency: string;
    tags: string[];
    /** The id of the import account this one replaces, '' for none. Not stored. */
    replaces: string;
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
      ends_on: '',
      monarch_account: '',
      enabled: true,
      currency: '',
      tags: [],
      replaces: '',
      ledgers: {},
    };
  }

  // Only a standard CSV states a currency; every other source's rows are USD.
  const CURRENCY_SOURCE = 'standard-csv';

  const currencyOptions = [
    { value: '', label: "Each row's own" },
    ...Intl.supportedValuesOf('currency').map((code) => ({ value: code, label: code })),
  ];

  /** The other accounts this one could take over from. */
  const replaceOptions = $derived([
    { value: '', label: 'None' },
    ...accounts
      .filter((a) => !editing || a.id !== editing.id)
      .map((a) => ({
        value: String(a.id),
        label: title(a),
        description: sourceLabel(a.source),
      })),
  ]);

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

  function startEdit(account: ImportAccount, replaces: number | null = null) {
    errors = {};
    form = {
      source: account.source,
      source_account: account.source_account,
      label: account.label,
      starts_on: account.starts_on ?? '',
      ends_on: account.ends_on ?? '',
      monarch_account: account.monarch_account,
      enabled: account.enabled,
      currency: account.currency,
      tags: [...account.tags],
      replaces: replaces === null ? '' : String(replaces),
      ledgers: { ...account.ledgers },
    };
    editing = account;
    editOpen = true;
  }

  // ----- overlapping sources -----

  function sideName(side: SourceOverlapSide): string {
    return `${side.label || side.source_account} (${sourceLabel(side.source)})`;
  }

  function overlapText(overlap: SourceOverlap): string {
    const [a, b] = overlap.import_accounts;
    const from = overlap.from ? ` from ${overlap.from}` : '';
    const until = overlap.until ? ` until ${overlap.until}` : '';
    return `${sideName(a)} and ${sideName(b)} both post to ${overlap.account} in ${overlap.ledger}${from}${until}.`;
  }

  /**
   * Opens the account that starts later, replacing the other: the newer
   * source takes over from its start date. With the same start, the one
   * added later.
   */
  function setReplacement(overlap: SourceOverlap) {
    const [a, b] = overlap.import_accounts;
    const aStart = a.starts_on ?? '';
    const bStart = b.starts_on ?? '';
    const newer = aStart > bStart || (aStart === bStart && a.id > b.id) ? a : b;
    const older = newer === a ? b : a;
    const account = accounts.find((x) => x.id === newer.id);
    if (account) startEdit(account, older.id);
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

  function sameList(a: string[], b: string[]): boolean {
    return a.length === b.length && a.every((name) => b.includes(name));
  }

  const routing = $derived(tagRouting(form.tags, ledgers));

  function tagError(message: string | null) {
    const { tags: _dropped, ...rest } = errors;
    errors = message ? { ...rest, tags: message } : rest;
  }

  /** A 400's field, with `ledgers.<name>` kept whole so it lands on that ledger's input. */
  function errorKey(field: string): string {
    if (field.startsWith('ledgers.')) return field;
    if (field.startsWith('tags[')) return 'tags';
    return field.split('.').pop() ?? field;
  }

  let tagPicker: ReturnType<typeof TagPicker> | undefined = $state();

  async function save() {
    errors = {};
    // A tag typed but not entered is saved with the rest, or refused beside its field.
    if (tagPicker && !tagPicker.flush()) return false;
    const account = editing;
    const ledgerMap = cleanLedgers(form.ledgers);
    const replaces = form.replaces ? Number(form.replaces) : undefined;
    try {
      if (account === null) {
        await createImportAccount({
          source: form.source,
          source_account: form.source_account,
          label: form.label.trim(),
          starts_on: form.starts_on || null,
          ends_on: form.ends_on || null,
          monarch_account: form.monarch_account.trim(),
          enabled: form.enabled,
          ...(form.source === CURRENCY_SOURCE && form.currency ? { currency: form.currency } : {}),
          ...(form.tags.length > 0 ? { tags: form.tags } : {}),
          ledgers: ledgerMap,
          ...(replaces !== undefined ? { replaces } : {}),
        });
      } else if (account) {
        const patch: ImportAccountInput = {};
        if (form.source_account !== account.source_account) {
          patch.source_account = form.source_account;
        }
        if (form.label.trim() !== account.label) patch.label = form.label.trim();
        if ((form.starts_on || null) !== account.starts_on)
          patch.starts_on = form.starts_on || null;
        if ((form.ends_on || null) !== account.ends_on) patch.ends_on = form.ends_on || null;
        if (form.monarch_account.trim() !== account.monarch_account) {
          patch.monarch_account = form.monarch_account.trim();
        }
        if (form.enabled !== account.enabled) patch.enabled = form.enabled;
        if (form.currency !== account.currency) patch.currency = form.currency;
        if (!sameList(form.tags, account.tags)) patch.tags = form.tags;
        if (replaces !== undefined) patch.replaces = replaces;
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

  /** The dates an account imports, '' when it imports every date. */
  function datesText(account: ImportAccount): string {
    const from = account.starts_on;
    const to = account.ends_on;
    if (from && to) return `from ${from} to ${to}`;
    if (from) return `from ${from}`;
    if (to) return `until ${to}`;
    return '';
  }
</script>

<Card
  title="Import accounts"
  description="Each account an import names, and the account it books against in each ledger. Where none is set, the ledger's default contra is used, shown in grey."
>
  {#snippet actions()}
    <Button variant="primary" size="sm" onclick={startAdd} disabled={!loaded}>Add account</Button>
  {/snippet}
  <LoadState scope="card" loading={!loaded} error={loadError} onRetry={load}>
    {#if overlaps.length > 0}
      <Alert appearance="inline" variant="warn" title="Overlapping sources">
        <p class="overlap-lead">
          Both sources import these dates, so a transaction seen by both is held as a possible
          duplicate. Ending one source where the other starts keeps each account to one source.
        </p>
        <ul class="list-reset overlap-list">
          {#each overlaps as overlap, i (i)}
            <li class="overlap-row">
              <span>{overlapText(overlap)}</span>
              <Button variant="secondary" size="sm" onclick={() => setReplacement(overlap)}
                >Set a replacement date</Button
              >
            </li>
          {/each}
        </ul>
      </Alert>
    {/if}
    {#if accounts.length === 0}
      <EmptyState size="sm"
        >No import accounts yet. An import asks for each new account it finds.</EmptyState
      >
    {:else}
      <div class="table-scroll table-scroll--bleed table--cards">
        <table class="table accounts-table" aria-label="Import accounts">
          <thead>
            <tr>
              <th class="col-grow">Account</th>
              {#each activeLedgers as ledger (ledger.name)}
                <th class="cell-wrap">{ledger.name}</th>
              {/each}
              <th class="col-dates">Dates</th>
              <th class="col-actions"><span class="visually-hidden">Actions</span></th>
            </tr>
          </thead>
          <tbody>
            {#each accounts as account (account.id)}
              {@const dates = datesText(account)}
              <tr>
                <td class="col-grow cell-primary cell-wrap">
                  <div class="vstack" style:--vstack-gap="0">
                    <span class="hstack wrap">
                      <span class="title-card">{title(account)}</span>
                      {#if !account.enabled}<Badge size="sm" variant="neutral">Not imported</Badge
                        >{/if}
                      {#each account.tags as tag (tag)}<Badge
                          size="sm"
                          variant={tagColor(tags, tag)}
                          uppercase={false}>#{tag}</Badge
                        >{/each}
                    </span>
                    <span class="caption">
                      {sourceLabel(account.source)}
                      {#if account.label}· <span class="mono">{account.source_account}</span>{/if}
                      {#if account.currency}· only {account.currency}{/if}
                    </span>
                    {#each account.missing_ledgers as gone (gone)}
                      <span><Badge size="sm" variant="warn">No such ledger: {gone}</Badge></span>
                    {/each}
                  </div>
                </td>
                {#each activeLedgers as ledger (ledger.name)}
                  {@const contra = account.ledgers[ledger.name.toLowerCase()]}
                  <td class="cell-wrap" class:card-hidden={!contra} data-label={ledger.name}>
                    {#if contra}
                      <AccountName name={contra} />
                    {:else if ledger.default_contra}
                      <AccountName name={ledger.default_contra} muted />
                    {:else}
                      <span class="muted">—</span>
                    {/if}
                  </td>
                {/each}
                <td
                  class="cell-wrap col-dates"
                  class:card-hidden={!dates && !account.monarch_account}
                >
                  <div class="vstack" style:--vstack-gap="0">
                    {#if dates}<span>{dates}</span>{/if}
                    {#if account.monarch_account}
                      <span class="caption">replaces {account.monarch_account} in Monarch</span>
                    {/if}
                  </div>
                </td>
                <td class="col-actions">
                  <KebabMenu items={menu(account)} ariaLabel="Actions for {title(account)}" />
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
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
      {#if form.source === CURRENCY_SOURCE}
        <Field
          label="Currency"
          error={errors.currency}
          description="Every row must be in this currency, and a row naming none takes it. With each row's own, a row naming none is USD."
        >
          <Select bind:value={form.currency} options={currencyOptions} fullWidth />
        </Field>
      {/if}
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
        label="Ends on"
        optional
        error={errors.ends_on}
        description="Rows dated on or after it are not imported."
      >
        <Input type="date" bind:value={form.ends_on} invalid={!!errors.ends_on} />
      </Field>
      {#if replaceOptions.length > 1}
        <Field
          label="Replaces"
          optional
          error={errors.replaces}
          description="Ends the chosen account on this one's start date, so one source imports the account at a time. Needs a start date."
        >
          <Select bind:value={form.replaces} options={replaceOptions} fullWidth />
        </Field>
      {/if}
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
      <Field
        label="Tag every row"
        optional
        error={errors.tags}
        warning={routing.unrouted.length > 0
          ? `No ledger takes ${routing.unrouted.map((t) => `#${t}`).join(' or ')}.`
          : undefined}
      >
        {#snippet description()}
          Adds a rule tagging every row of this account. The rule is listed with your other rules.
          {#if routing.books.length > 0}
            Also books into {routing.books.join(' and ')}.
          {/if}
        {/snippet}
        <TagPicker
          bind:this={tagPicker}
          bind:value={form.tags}
          {tags}
          invalid={!!errors.tags}
          onError={tagError}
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
  .accounts-table td {
    vertical-align: top;
  }

  /* As a table: the account keeps room to read, and the columns after it
     wrap instead of pushing the action menu out of the card. */
  @container (min-width: 40.0625rem) {
    /* Not the 100% grow column: each column gets its content's width while
       the card has room, and they share the squeeze when it does not. */
    .accounts-table .col-grow {
      width: auto;
      min-width: 12rem;
    }

    .accounts-table .col-dates {
      width: 9rem;
      min-width: 8rem;
    }
  }

  .overlap-lead {
    margin: 0;
  }

  .overlap-list {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    margin-top: var(--space-2);
  }

  .overlap-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }
</style>
