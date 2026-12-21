<script lang="ts">
  import { untrack } from 'svelte';
  import {
    Alert,
    Badge,
    Button,
    Card,
    Checkbox,
    Disclosure,
    Field,
    Input,
    Select,
    SignedValue,
    StatTile,
    StatusDot,
    Timestamp,
  } from '@minot/ui';
  import {
    conversionCsvUrl,
    type Conversion,
    type ImportAccount,
    type StageConversionInput,
  } from '$lib/money/api';
  import { currencySuffix } from '$lib/money/currency';
  import {
    NEW_ACCOUNT,
    conversionTotals,
    firstLines,
    initialAccount,
    kindLabel,
    methodLabel,
    passedChecks,
    periodLabel,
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
  const passed = $derived(passedChecks(checks));
  const reconciliation = $derived(checks.reconciliation);
  const downloadHref = $derived(
    conversionCsvUrl(conversion.id, { account: askAccount ? account : '', flipSigns: flip }),
  );
  const downloadName = $derived(
    `${conversion.filename.replace(/\.[^.]+$/, '') || 'statement'}.standard.csv`,
  );
  const accountOptions = $derived([
    ...existing.map((name) => ({ value: name, label: name })),
    { value: NEW_ACCOUNT, label: 'New account…' },
  ]);
  const canContinue = $derived(
    !continuing &&
      rowCount > 0 &&
      (!askAccount || account.length > 0) &&
      (!offerRemember || !remember || layoutLabel.trim().length > 0),
  );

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

<div class="vstack conversion">
  <Card
    title={conversion.filename || 'Statement'}
    description={methodLabel(conversion) || undefined}
  >
    {#snippet status()}
      <Badge size="sm" variant="neutral" tone="subtle">{kindLabel(conversion.kind)}</Badge>
    {/snippet}
    <div class="vstack statement">
      {#if conversion.previously_imported_at}
        <Alert appearance="inline" variant="info">
          This file was imported on <Timestamp value={conversion.previously_imported_at} />.
          Importing it again stores nothing that is already stored.
        </Alert>
      {/if}
      {#if reconciliation?.state === 'mismatch'}
        <Alert variant="warn" title="Balances do not reconcile">
          The statement's opening and closing balances differ from the sum of the rows by
          {reconciliation.difference}. Check the rows against the statement before you import.
        </Alert>
      {/if}
      {#if checks.balance_check === 'reversed'}
        <Alert variant="warn" title="The amounts look reversed">
          The running balance moves against the amounts, so Amounts are reversed is ticked. Untick
          it if the rows read the right way round.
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

      <div class="card-grid tiles">
        <StatTile
          label="Period"
          value={periodLabel(checks)}
          sub="{rowCount} {rowCount === 1 ? 'row' : 'rows'}"
        />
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

      {#if passed.length > 0 || warnings.length > 0 || errors.shown.length > 0}
        <ul class="list-reset checks" aria-label="Checks">
          {#each passed as line (line)}
            <li><StatusDot tone="success" size="sm" label={line} showLabel /></li>
          {/each}
          {#each warnings as warning, i (i)}
            <li><StatusDot tone="info" size="sm" label={warning} showLabel /></li>
          {/each}
          {#if errors.shown.length > 0}
            <li>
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
            </li>
          {/if}
        </ul>
      {/if}

      {#if rows.length > 0}
        <div class="vstack rows">
          <h3 class="micro-label">
            {rowCount > rows.length ? `The first ${rows.length} of ${rowCount} rows` : 'Rows'}
          </h3>
          <div class="table-scroll rows-scroll">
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
                    <td class="num"
                      ><SignedValue
                        value={Number(row.amount)}
                        signed={false}
                        suffix={currencySuffix(row.currency)}
                      /></td
                    >
                    {#if conversion.accounts_in_file}<td class="cell-wrap">{row.account}</td>{/if}
                  </tr>
                {/each}
              </tbody>
            </table>
          </div>
        </div>
      {/if}
    </div>
  </Card>

  <Card
    title={askAccount ? 'Statement account' : 'Before you continue'}
    description={askAccount
      ? 'What imports call this card or bank account. Keep it the same every month, so its rows dedup. You choose the ledger account it books to on the next step.'
      : undefined}
  >
    <ul class="list-reset divided-list choices">
      {#if askAccount && existing.length > 0}
        <li>
          <Field
            label="Account"
            layout="inline"
            description={accountChoice === NEW_ACCOUNT
              ? undefined
              : 'Imported before: its rows dedup against earlier statements and its ledger mapping is reused.'}
          >
            <Select
              value={accountChoice}
              onValueChange={(v) => {
                accountChoice = v;
                stageError = '';
              }}
              options={accountOptions}
              fullWidth
            />
          </Field>
        </li>
      {/if}
      {#if askAccount && accountChoice === NEW_ACCOUNT}
        <li>
          <Field
            label={existing.length > 0 ? 'New account name' : 'Account name'}
            layout="inline"
            badge="New"
            error={stageError}
            description="The first statement for this account."
          >
            <Input
              bind:value={newAccount}
              placeholder="Example Bank …0042"
              autocomplete="off"
              invalid={!!stageError}
              oninput={() => (stageError = '')}
            />
          </Field>
        </li>
      {/if}
      <li>
        <Field
          label="Amounts are reversed"
          layout="inline"
          checkbox
          description="Turns every sign over: purchases and withdrawals must be negative."
        >
          <Checkbox bind:checked={flip} />
        </Field>
      </li>
      {#if offerRemember}
        <li>
          <Field
            label="Remember this layout"
            layout="inline"
            checkbox
            description="The next file with the same columns is read without the model."
          >
            <Checkbox bind:checked={remember} />
          </Field>
        </li>
        {#if remember}
          <li>
            <Field label="Layout name" layout="inline">
              <Input bind:value={layoutLabel} maxlength={120} autocomplete="off" />
            </Field>
          </li>
        {/if}
      {/if}
    </ul>
    {#if stageError && (!askAccount || accountChoice !== NEW_ACCOUNT)}
      <p class="form-error" role="alert">{stageError}</p>
    {/if}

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
        disabled={!canContinue}>Continue</Button
      >
    {/snippet}
  </Card>
</div>

<style>
  .conversion {
    --vstack-gap: var(--space-4);
  }

  .statement {
    --vstack-gap: var(--space-3);
  }

  .tiles {
    --card-min: 10rem;
  }

  .checks {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }

  .rows {
    --vstack-gap: var(--space-2);
  }

  .rows h3 {
    margin: 0;
  }

  .rows-scroll {
    max-height: 24rem;
    overflow-y: auto;
  }

  .rows-table {
    min-width: 32rem;
  }

  .rows-table td {
    vertical-align: top;
  }
</style>
