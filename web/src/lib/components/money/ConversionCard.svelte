<script lang="ts">
  import { untrack } from 'svelte';
  import {
    Alert,
    Button,
    Card,
    Checkbox,
    Disclosure,
    Field,
    Input,
    Select,
    SignedValue,
    StatTile,
  } from '@minot/ui';
  import {
    conversionCsvUrl,
    type Conversion,
    type ImportAccount,
    type StageConversionInput,
  } from '$lib/money/api';
  import {
    NEW_ACCOUNT,
    conversionTotals,
    firstLines,
    initialAccount,
    methodLabel,
    shownRows,
    standardAccounts,
  } from '$lib/money/statementConversion';

  /**
   * A converted statement before it is staged: what was found, the checks,
   * the first rows, and the three choices staging takes (the account, the
   * sign, whether to keep a layout the model wrote). Continue hands them to
   * the page, which stages and shows the preview; nothing here writes.
   *
   * The page keys this on the conversion, so the choices start from the
   * conversion that was handed in and a new one starts them again.
   */
  interface Props {
    conversion: Conversion;
    importAccounts: ImportAccount[];
    /** Stages with the choices. A rejection is about them (the account) and is shown beside the field. */
    onContinue: (input: StageConversionInput) => Promise<void>;
    onCancel: () => void;
  }

  let { conversion, importAccounts, onContinue, onCancel }: Props = $props();

  const existing = $derived(standardAccounts(importAccounts));
  const start = untrack(() =>
    initialAccount(conversion.account_hint, standardAccounts(importAccounts)),
  );
  let accountChoice = $state(start.choice);
  let newAccount = $state(start.newAccount);
  let flip = $state(untrack(() => conversion.checks.balance_check === 'reversed'));
  let remember = $state(true);
  let layoutLabel = $state(untrack(() => conversion.label));
  let stageError = $state('');
  let continuing = $state(false);

  const checks = $derived(conversion.checks);
  const askAccount = $derived(!conversion.accounts_in_file);
  const offerRemember = $derived(conversion.method === 'model_layout');
  const account = $derived(accountChoice === NEW_ACCOUNT ? newAccount.trim() : accountChoice);
  const totals = $derived(conversionTotals(checks, flip));
  const rows = $derived(shownRows(conversion.rows, flip));
  const rowCount = $derived(checks.rows ?? conversion.rows.length);
  const errors = $derived(firstLines(checks.errors ?? []));
  const ungrounded = $derived(firstLines(checks.ungrounded ?? []));
  const warnings = $derived(checks.warnings ?? []);
  const reconciliation = $derived(checks.reconciliation);
  const downloadHref = $derived(
    conversionCsvUrl(conversion.id, { account: askAccount ? account : '', flipSigns: flip }),
  );
  const downloadName = $derived(
    `${conversion.filename.replace(/\.[^.]+$/, '') || 'statement'}.standard.csv`,
  );
  const accountOptions = $derived([
    ...existing.map((name) => ({ value: name, label: name })),
    { value: NEW_ACCOUNT, label: 'New account' },
  ]);
  const canContinue = $derived(
    !continuing &&
      rowCount > 0 &&
      (!askAccount || account.length > 0) &&
      (!offerRemember || !remember || layoutLabel.trim().length > 0),
  );

  function summaryLine(): string {
    const parts = [`${rowCount} ${rowCount === 1 ? 'row' : 'rows'}`];
    if (checks.first_date && checks.last_date) {
      parts.push(
        checks.first_date === checks.last_date
          ? checks.first_date
          : `${checks.first_date} to ${checks.last_date}`,
      );
    }
    const method = methodLabel(conversion);
    if (method) parts.push(method);
    return parts.join(' · ');
  }

  async function submit() {
    stageError = '';
    const input: StageConversionInput = { flip_signs: flip };
    if (askAccount) input.account = account;
    if (offerRemember) {
      input.remember_layout = remember;
      if (remember) input.layout_label = layoutLabel.trim();
    }
    continuing = true;
    try {
      await onContinue(input);
    } catch (e) {
      // The page reports every other refusal; what is left is about the choices.
      stageError = e instanceof Error ? e.message : 'The statement could not be staged';
    } finally {
      continuing = false;
    }
  }
</script>

<Card title={conversion.filename || 'Statement'} variant="flat" padding="sm">
  <div class="vstack conversion">
    <p class="title-section summary">{summaryLine()}</p>

    {#if conversion.previously_imported_at}
      <Alert appearance="inline" variant="info">
        This file was imported on {conversion.previously_imported_at.slice(0, 10)}. Importing it
        again stores nothing that is already stored.
      </Alert>
    {/if}

    <div class="card-grid tiles">
      <StatTile label="Rows" value={rowCount} />
      <StatTile
        label="Outflows"
        sub="{totals.outflowCount} {totals.outflowCount === 1 ? 'row' : 'rows'}"
      >
        <SignedValue value={Number(totals.outflowTotal)} signed={false} />
      </StatTile>
      <StatTile
        label="Inflows"
        sub="{totals.inflowCount} {totals.inflowCount === 1 ? 'row' : 'rows'}"
      >
        <SignedValue value={Number(totals.inflowTotal)} signed={false} />
      </StatTile>
    </div>

    {#if reconciliation?.state === 'reconciled'}
      <p class="caption note">Balances reconcile with the rows.</p>
    {:else if reconciliation?.state === 'mismatch'}
      <Alert variant="warn" title="Balances do not reconcile">
        The statement's opening and closing balances differ from the sum of the rows by
        {reconciliation.difference}. Check the rows against the statement before you import.
      </Alert>
    {/if}
    {#if checks.balance_check === 'reversed'}
      <Alert variant="warn" title="The amounts look reversed">
        The running balance moves against the amounts, so Amounts are reversed is ticked. Untick it
        if the table below reads the right way round.
      </Alert>
    {:else if checks.balance_check === 'inconsistent'}
      <Alert variant="warn" title="The running balance does not follow the rows">
        Often the file is sorted by something other than the date. Check the rows before you
        continue.
      </Alert>
    {/if}
    {#if ungrounded.shown.length > 0}
      <Alert
        variant="warn"
        title="{checks.ungrounded?.length} {checks.ungrounded?.length === 1
          ? 'row was'
          : 'rows were'} left out"
      >
        <ul class="list-reset">
          {#each ungrounded.shown as item, i (i)}<li>Page {item.page}: {item.message}</li>{/each}
          {#if ungrounded.more > 0}<li>and {ungrounded.more} more</li>{/if}
        </ul>
      </Alert>
    {/if}
    {#if errors.shown.length > 0}
      <Disclosure
        summary="{checks.errors?.length} {checks.errors?.length === 1
          ? 'row'
          : 'rows'} could not be read"
      >
        <ul class="list-reset caption">
          {#each errors.shown as err, i (i)}
            <li>Line {err.line}{err.column ? `, ${err.column}` : ''}: {err.message}</li>
          {/each}
          {#if errors.more > 0}<li>and {errors.more} more</li>{/if}
        </ul>
      </Disclosure>
    {/if}
    {#each warnings as warning, i (i)}
      <Alert appearance="inline" variant="info">{warning}</Alert>
    {/each}

    {#if rows.length > 0}
      <div class="table-scroll">
        <table class="table table--fixed rows-table" aria-label="First rows">
          <colgroup>
            <col style:width="7rem" />
            <col />
            <col style:width="8rem" />
            {#if conversion.accounts_in_file}<col style:width="12rem" />{/if}
          </colgroup>
          <thead>
            <tr>
              <th>Date</th>
              <th>Description</th>
              <th class="num">Amount</th>
              {#if conversion.accounts_in_file}<th>Account</th>{/if}
            </tr>
          </thead>
          <tbody>
            {#each rows as row, i (i)}
              <tr>
                <td>{row.date}</td>
                <td class="cell-wrap">{row.description}</td>
                <td class="num"><SignedValue value={Number(row.amount)} signed={false} /></td>
                {#if conversion.accounts_in_file}<td class="cell-wrap">{row.account}</td>{/if}
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
      {#if rowCount > rows.length}
        <p class="caption note">The first {rows.length} of {rowCount} rows.</p>
      {/if}
    {/if}

    <div class="vstack choices">
      {#if askAccount}
        <div class="hstack wrap control-row account-row">
          <Field
            label="Account"
            layout="compact"
            description="The account this statement is for. Use the same one every month, so its rows dedup and keep their mapping."
          >
            <Select
              value={accountChoice}
              onValueChange={(v) => {
                accountChoice = v;
                stageError = '';
              }}
              options={accountOptions}
              size="md"
            />
          </Field>
          {#if accountChoice === NEW_ACCOUNT}
            <Field label="New account name" layout="compact" error={stageError}>
              <Input
                bind:value={newAccount}
                placeholder="Example Bank …0042"
                autocomplete="off"
                invalid={!!stageError}
                oninput={() => (stageError = '')}
              />
            </Field>
          {/if}
        </div>
      {/if}
      {#if stageError && (!askAccount || accountChoice !== NEW_ACCOUNT)}
        <p class="form-error" role="alert">{stageError}</p>
      {/if}
      <Checkbox
        bind:checked={flip}
        label="Amounts are reversed"
        description="Turns every sign over: purchases and withdrawals must be negative."
      />
      {#if offerRemember}
        <Checkbox
          bind:checked={remember}
          label="Remember this layout"
          description="The next file with the same columns is read without the model."
        />
        {#if remember}
          <!-- A compact Field's flex basis is a row width; in this column it became a height. -->
          <div>
            <Field label="Layout name" layout="compact">
              <Input bind:value={layoutLabel} maxlength={120} autocomplete="off" />
            </Field>
          </div>
        {/if}
      {/if}
    </div>
  </div>

  {#snippet footer()}
    <Button variant="secondary" size="sm" href={downloadHref} download={downloadName}
      >Download CSV</Button
    >
    <Button variant="secondary" size="sm" onclick={onCancel} disabled={continuing}>Cancel</Button>
    <Button
      variant="primary"
      size="sm"
      onclick={submit}
      loading={continuing}
      loadingLabel="Reading…"
      disabled={!canContinue}>Continue to preview</Button
    >
  {/snippet}
</Card>

<style>
  .summary,
  .note {
    margin: 0;
  }

  .tiles {
    --card-min: 9rem;
  }

  .rows-table {
    min-width: 32rem;
  }

  .rows-table td {
    vertical-align: top;
  }

  .choices {
    --vstack-gap: var(--space-3);
  }

  .account-row {
    align-items: flex-start;
  }
</style>
