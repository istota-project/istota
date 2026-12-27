<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { latest } from '@minot/ui/ui/latest';
  import { X } from '@lucide/svelte';
  import { base } from '$app/paths';
  import {
    Alert,
    Input,
    Select,
    Card,
    Checkbox,
    Disclosure,
    Field,
    Button,
    IconButton,
    AutocompleteInput,
    FormGrid,
    FormStack,
    SettingsLayout,
  } from '@minot/ui';
  import { createDraft } from '@minot/ui/ui/draft.svelte';
  import { useHeaderSave } from '@minot/ui/stores/headerSave';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import TaxDisclaimer from '$lib/components/money/TaxDisclaimer.svelte';
  import TaxRatesCard from '$lib/components/money/TaxRatesCard.svelte';
  import PayrollRatesCard from '$lib/components/money/PayrollRatesCard.svelte';
  import {
    getResolvedTaxRates,
    getTaxJurisdictions,
    getTaxSettings,
    getTaxPatterns,
    putTaxPatterns,
    getTaxAccounts,
    type TaxAccountsView,
    type TaxPatterns,
    updateTaxSettings,
    type FilingStatus,
    type FilingStatusOption,
    type ResolvedRates,
    type TaxJurisdiction,
    type TaxSettings,
  } from '$lib/money/api';
  import { formatDecimal, formatShare, formatWholeDollar } from '$lib/format';
  import { accountPattern, parseAccountPattern, patternMatches } from '$lib/money/taxPatterns';
  import { parseNumber } from '@minot/ui/ui/parse';

  let settings = $state<TaxSettings | null>(null);
  let resolved = $state<ResolvedRates | null>(null);
  let jurisdictions = $state<TaxJurisdiction[]>([]);
  let filingStatuses = $state<FilingStatusOption[]>([]);
  let safeHarborAgiThreshold = $state<Partial<Record<FilingStatus, number>>>({});
  let loading = $state(true);
  let loadError = $state('');
  let saving = $state(false);
  const patterns = createDraft<TaxPatterns>({ se_income: [], se_expense: [] });
  let taxView = $state<TaxAccountsView | null>(null);
  let taxViewFailed = $state(false);
  const taxViewLoads = latest();
  onDestroy(() => taxViewLoads.dispose());
  const PATTERN_KINDS = [
    { kind: 'se_income', label: 'SE income', root: 'Income:' },
    { kind: 'se_expense', label: 'SE expenses', root: 'Expenses:' },
  ] as const;
  type PatternKind = (typeof PATTERN_KINDS)[number]['kind'];

  function patternProblem(values: string[]) {
    if (!values.length || values.some((value) => !value.trim())) {
      return 'Count at least one account, or add a pattern, with no blank rows.';
    }
    try {
      // The server's check is Python's; this catches what a person mistypes. A
      // picked pattern is valid by construction and not JavaScript everywhere.
      for (const value of values) {
        if (parseAccountPattern(value.trim())) continue;
        if (new RegExp(`^(?:${value.trim()})`).test('')) return 'This matches every account.';
      }
    } catch {
      return 'Not a valid regular expression.';
    }
    return '';
  }

  let viewAccounts = $derived(taxView && taxView.reason === null ? taxView.accounts : []);

  // Everything below follows the unsaved draft, so a tick shows at once.
  function matchedAccounts(pattern: string) {
    return viewAccounts.filter((row) => patternMatches(pattern.trim(), row.account));
  }

  function ownPatternIndex(kind: PatternKind, account: string): number {
    return patterns.value[kind].findIndex(
      (value) => parseAccountPattern(value.trim())?.account === account,
    );
  }

  /** The pattern other than the account's own that counts it, if any. */
  function coveredBy(kind: PatternKind, account: string): string | null {
    const own = ownPatternIndex(kind, account);
    const found = patterns.value[kind].find(
      (value, index) => index !== own && patternMatches(value.trim(), account),
    );
    if (found === undefined) return null;
    return parseAccountPattern(found.trim())?.account ?? found;
  }

  function hasSubaccounts(account: string): boolean {
    return viewAccounts.some((row) => row.account.startsWith(`${account}:`));
  }

  function setCounted(kind: PatternKind, account: string, counted: boolean) {
    const own = ownPatternIndex(kind, account);
    if (counted && own < 0) patterns.value[kind].push(accountPattern(account, false));
    if (!counted && own >= 0) patterns.value[kind].splice(own, 1);
  }

  function setSubtree(kind: PatternKind, account: string, subtree: boolean) {
    const own = ownPatternIndex(kind, account);
    if (own >= 0) patterns.value[kind][own] = accountPattern(account, subtree);
  }

  let notCounted = $derived(
    viewAccounts.filter(
      (row) =>
        row.posted &&
        (row.account.startsWith('Income:') || row.account.startsWith('Expenses:')) &&
        !PATTERN_KINDS.some(({ kind }) =>
          patterns.value[kind].some((value) => patternMatches(value.trim(), row.account)),
        ),
    ),
  );

  function fmtAmount(n: number): string {
    return (n < 0 ? '-$' : '$') + formatDecimal(Math.abs(n));
  }

  /** The tax ledger's accounts; optional, so a ledger read must not block editing settings. */
  async function loadTaxView() {
    const current = taxViewLoads.next();
    let view: TaxAccountsView | null = null;
    try {
      view = await getTaxAccounts(taxYear);
    } catch {
      view = null;
    }
    // The year field fires on each keystroke, so an older reply can land last.
    if (!current()) return;
    taxView = view;
    taxViewFailed = view === null;
  }

  // Only an edited list blocks Save: a ledger with no patterns stored must
  // still be able to save its other tax settings.
  // Only a first load that failed: its empty lists must not be saved. A reload
  // failing after a save leaves a form still holding real values.
  let loadFailed = $derived(!settings && !!loadError);
  let hasPatternProblem = $derived(
    patterns.dirty && PATTERN_KINDS.some(({ kind }) => !!patternProblem(patterns.value[kind])),
  );

  // Settings and patterns are held until the app-bar Save. The rate cards have
  // their own Edit dialogs and write at once.
  let settingsPatch = $state<Partial<TaxSettings>>({});

  let dirty = $derived(Object.keys(settingsPatch).length > 0 || patterns.dirty);

  // What the form shows: the pending edit if there is one, else what loaded.
  let filingStatus = $derived(settingsPatch.filing_status ?? settings?.filing_status ?? 'mfj');
  let taxYear = $derived(settingsPatch.tax_year ?? settings?.tax_year ?? new Date().getFullYear());
  let stateCode = $derived(settingsPatch.state ?? settings?.state ?? '');

  type PriorYearKey =
    'prior_year_federal_tax' | 'prior_year_state_tax' | 'prior_year_agi' | 'prior_year_state_agi';
  function priorYearValue(key: PriorYearKey): number | null {
    if (key in settingsPatch) return settingsPatch[key] ?? null;
    return settings?.[key] ?? null;
  }

  let selectedJurisdiction = $derived(jurisdictions.find((j) => j.code === stateCode) ?? null);

  // The server owns the list and the labels. A response without them still
  // renders, offering only the status already set.
  let filingOptions = $derived(
    filingStatuses.length ? filingStatuses : [{ value: filingStatus, label: filingStatus }],
  );

  let agiHint = $derived.by(() => {
    const threshold = safeHarborAgiThreshold[filingStatus];
    const over =
      threshold === undefined
        ? 'Over the threshold for your filing status'
        : `Over ${formatWholeDollar(threshold)}`;
    return `${over}, the prior-year side of the required payment is 110% of last year's tax rather than 100%.`;
  });

  // The resolved block follows the picked state and status, so this is the
  // rule the estimate will apply once saved.
  let stateRule = $derived(resolved?.state?.code === stateCode ? resolved.state : null);
  let stateAgiRule = $derived(
    stateRule?.safe_harbor?.prior_year?.agi_basis === 'state'
      ? stateRule.safe_harbor.prior_year
      : null,
  );

  let stateAgiHint = $derived.by(() => {
    if (!stateRule || !stateAgiRule || stateAgiRule.higher_when_agi_over === null) return undefined;
    const higher = stateAgiRule.higher_share ?? stateAgiRule.share;
    return `Over ${formatWholeDollar(stateAgiRule.higher_when_agi_over)} of last year's ${stateRule.name} AGI, the prior-year side is ${formatShare(higher)} of last year's state tax rather than ${formatShare(stateAgiRule.share)}.`;
  });

  let stateAgiDescription = $derived.by(() => {
    if (!stateAgiRule || priorYearValue('prior_year_state_agi') !== null) return undefined;
    if (priorYearValue('prior_year_agi') !== null) {
      return 'Not entered, so your federal adjusted gross income is used.';
    }
    const higher = stateAgiRule.higher_share ?? stateAgiRule.share;
    return `Not entered, and neither is federal adjusted gross income, so the estimate assumes ${formatShare(higher)} of last year's state tax.`;
  });

  // Only where there is a state target to apply a rule to: no caption for a
  // state with no income tax, no brackets, or an unknown code.
  let unbundledRuleCaption = $derived.by(() => {
    if (!stateRule || !stateRule.available || stateRule.safe_harbor) return undefined;
    const base = `${stateRule.name}'s own safe-harbor rule is not bundled, so the estimate applies the federal rule to its tax.`;
    return stateRule.safe_harbor_omitted_reason
      ? `${base} ${stateRule.safe_harbor_omitted_reason}`
      : base;
  });

  let stateOptions = $derived([
    { value: '', label: 'No state income tax' },
    ...jurisdictions.map((j) => ({
      value: j.code,
      label: j.taxes_income ? j.name : `${j.name} (no income tax)`,
    })),
  ]);

  // Said before they pick rather than after — the difference between choosing a
  // state and discovering the page cannot compute one.
  let stateHint = $derived.by(() => {
    if (!selectedJurisdiction) return '';
    if (!selectedJurisdiction.taxes_income) {
      return `${selectedJurisdiction.name} levies no individual income tax on wage or self-employment income, so no state figures are shown.`;
    }
    if (!selectedJurisdiction.has_bundled_data) {
      return `No rates are bundled for ${selectedJurisdiction.name}. Enter its brackets below, or the estimate will show federal only.`;
    }
    return '';
  });

  async function load() {
    loading = true;
    try {
      const [s, j, p, rates] = await Promise.all([
        getTaxSettings(),
        getTaxJurisdictions(),
        getTaxPatterns(),
        getResolvedTaxRates(),
      ]);
      settings = s;
      jurisdictions = j.jurisdictions;
      filingStatuses = j.filing_statuses ?? [];
      safeHarborAgiThreshold = j.safe_harbor_agi_threshold ?? {};
      resolved = rates;
      patterns.reset(p);
      loadError = '';
      void loadTaxView();
    } catch (e) {
      loadError = e instanceof Error ? e.message : 'Failed to load tax settings';
    } finally {
      loading = false;
    }
  }

  /** Re-read the resolved rates for a (year, status) the user has not saved yet. */
  async function reloadResolved() {
    try {
      resolved = await getResolvedTaxRates({
        year: taxYear,
        filingStatus,
        // Passed explicitly, including '' — the preview has to follow the
        // pick, or the form shows the previous state's brackets under the new
        // state's name.
        state: stateCode,
      });
    } catch {
      // Non-fatal: the form keeps the figures it already has, and the Save is
      // still what decides. A failed preview should not block an edit.
    }
  }

  function editSettings(patch: Partial<TaxSettings>) {
    settingsPatch = { ...settingsPatch, ...patch };
  }

  async function save() {
    if (saving || loading || loadFailed || hasPatternProblem) return;
    saving = true;
    try {
      if (Object.keys(settingsPatch).length) {
        await updateTaxSettings(settingsPatch);
      }
      if (patterns.dirty) {
        await putTaxPatterns({
          se_income: patterns.value.se_income.map((value) => value.trim()),
          se_expense: patterns.value.se_expense.map((value) => value.trim()),
        });
        patterns.reset();
      }
      settingsPatch = {};
      await load();
      notifySuccess('Tax settings saved');
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to save tax settings');
    } finally {
      saving = false;
    }
  }

  useHeaderSave(() => ({
    dirty,
    saving,
    save,
    disabled: loading || loadFailed || hasPatternProblem,
  }));

  onMount(() => {
    void load();
  });
</script>

<SettingsLayout
  title="Taxes"
  description="The rates behind the quarterly estimate, and where they came from. Shipped figures are used unless you override them."
  {loading}
  error={settings ? loadError : ''}
  loadError={settings ? '' : loadError}
  onRetry={load}
>
  <Card title="Filing">
    <FormGrid min="12rem">
      <Field label="Filing status">
        <Select
          fullWidth
          value={filingStatus}
          options={filingOptions}
          onValueChange={(v: string) => {
            editSettings({ filing_status: v as FilingStatus });
            reloadResolved();
          }}
        />
      </Field>

      <Field
        label="Tax year"
        hint="The year the estimate is for. Rates are per-year; changing this changes which set you are editing below."
      >
        <Input
          type="number"
          value={taxYear}
          oninput={(e) => {
            const v = Number((e.currentTarget as HTMLInputElement).value);
            if (Number.isFinite(v) && v > 1900) {
              editSettings({ tax_year: v });
              reloadResolved();
              void loadTaxView();
            }
          }}
        />
      </Field>

      <Field label="State" warning={stateHint || undefined}>
        <Select
          fullWidth
          value={stateCode}
          options={stateOptions}
          onValueChange={(v: string) => {
            editSettings({ state: v });
            reloadResolved();
          }}
        />
      </Field>
    </FormGrid>
  </Card>

  <Card
    title="Last year's return"
    description="On either method, last year's tax sets this year's required payment when it is less than 90% of this year's."
  >
    <FormGrid min="18rem">
      <Field label="Federal tax" hint="The total tax on last year's federal return.">
        <Input
          type="number"
          prefix="$"
          class="num"
          value={priorYearValue('prior_year_federal_tax') ?? ''}
          oninput={(e) =>
            editSettings({
              prior_year_federal_tax:
                parseNumber((e.currentTarget as HTMLInputElement).value, 'float') ?? 0,
            })}
        />
      </Field>
      <Field
        label="Federal adjusted gross income"
        warning={priorYearValue('prior_year_agi') === null
          ? 'Not entered, so the estimate assumes 110% of last year’s tax.'
          : undefined}
        hint={agiHint}
      >
        <Input
          type="number"
          prefix="$"
          class="num"
          value={priorYearValue('prior_year_agi') ?? ''}
          oninput={(e) =>
            editSettings({
              prior_year_agi: parseNumber((e.currentTarget as HTMLInputElement).value, 'float'),
            })}
        />
      </Field>
      {#if stateCode}
        <Field label="State tax" description={unbundledRuleCaption}>
          <Input
            type="number"
            prefix="$"
            class="num"
            value={priorYearValue('prior_year_state_tax') ?? ''}
            oninput={(e) =>
              editSettings({
                prior_year_state_tax:
                  parseNumber((e.currentTarget as HTMLInputElement).value, 'float') ?? 0,
              })}
          />
        </Field>
        {#if stateAgiRule}
          <Field
            label="State adjusted gross income"
            hint={stateAgiHint}
            description={stateAgiDescription}
          >
            <Input
              type="number"
              prefix="$"
              class="num"
              value={priorYearValue('prior_year_state_agi') ?? ''}
              oninput={(e) =>
                editSettings({
                  prior_year_state_agi: parseNumber(
                    (e.currentTarget as HTMLInputElement).value,
                    'float',
                  ),
                })}
            />
          </Field>
        {/if}
      {/if}
    </FormGrid>
  </Card>

  <Card
    title="Accounts counted as self-employment"
    description="Net SE income is the counted income less the counted expenses, read from the ledger used for tax calculations."
  >
    {#if taxView && taxView.reason !== null}
      <Alert appearance="inline" variant="warn">
        {#if taxView.reason === 'tax_ledger_missing'}
          The tax ledger, {taxView.ledger}, has no file any more.
        {:else}
          No ledger is used for tax calculations, so the estimate counts no self-employment income.
        {/if}
        <a href="{base}/money/settings/ledgers">Choose one under Ledgers</a>
      </Alert>
    {:else if taxViewFailed}
      <p class="caption">The tax ledger could not be read, so its accounts are not listed.</p>
    {:else if taxView}
      <p class="caption">From the {taxView.ledger} ledger, with {taxView.year} totals.</p>
      {#if notCounted.length}
        <Alert appearance="inline" variant="warn">
          Not counted, with postings in {taxView.year}:
          {notCounted.map((row) => `${row.account} (${fmtAmount(row.amount)})`).join(', ')}. Tick
          them below if they are self-employment.
        </Alert>
      {/if}
    {/if}
    <FormStack disabled={saving}>
      {#each PATTERN_KINDS as { kind, label, root } (kind)}
        <Field
          {label}
          wide
          error={patterns.dirty ? patternProblem(patterns.value[kind]) : ''}
          description={!patterns.dirty && !patterns.value[kind].length
            ? 'None set, so the estimate counts none.'
            : undefined}
        >
          <ul class="list-reset account-picks" aria-label={`${label} accounts`}>
            {#each viewAccounts.filter((row) => row.account.startsWith(root)) as row (row.account)}
              {@const own = ownPatternIndex(kind, row.account)}
              {@const cover = coveredBy(kind, row.account)}
              <li class="account-pick">
                <div class="account-pick-choice">
                  <Checkbox
                    label={row.account}
                    checked={own >= 0 || !!cover}
                    disabled={!!cover && own < 0}
                    description={cover && own < 0 ? `Counted by ${cover}` : undefined}
                    onchange={(checked: boolean) => setCounted(kind, row.account, checked)}
                  />
                  {#if own >= 0 && hasSubaccounts(row.account)}
                    <Checkbox
                      label="With its subaccounts"
                      tone="muted"
                      ariaLabel={`Count the subaccounts of ${row.account}`}
                      checked={!!parseAccountPattern(patterns.value[kind][own].trim())?.subtree}
                      onchange={(checked: boolean) => setSubtree(kind, row.account, checked)}
                    />
                  {/if}
                </div>
                <span class="num caption">{fmtAmount(row.amount)}</span>
              </li>
            {:else}
              {#if taxView && taxView.reason === null}
                <li class="caption">No {root.slice(0, -1)} accounts in this ledger.</li>
              {/if}
            {/each}
          </ul>
        </Field>
      {/each}
      <Disclosure summary="Advanced: patterns">
        <p class="caption">
          Each pattern is a regular expression anchored at the start of the account name, read
          without case, so <code>Income:Consulting</code> also counts its subaccounts. A ticked account
          is stored as an exact pattern.
        </p>
        {#each PATTERN_KINDS as { kind, label, root } (kind)}
          <Field {label} wide>
            <div class="vstack" style:--vstack-gap="var(--space-2)">
              {#each patterns.value[kind] as value, index (index)}
                {@const matched = matchedAccounts(value)}
                <div class="pattern-row">
                  <AutocompleteInput
                    ariaLabel={`${label} pattern ${index + 1}`}
                    bind:value={patterns.value[kind][index]}
                    options={viewAccounts
                      .map((row) => row.account)
                      .filter((account) => account.startsWith(root))}
                    monospace
                  />
                  <IconButton
                    icon={X}
                    size="sm"
                    danger
                    label={`Remove ${label} pattern ${index + 1}`}
                    onclick={() => {
                      patterns.value[kind].splice(index, 1);
                    }}
                  />
                </div>
                {#if taxView && taxView.reason === null && value.trim()}
                  {#if matched.length}
                    <ul
                      class="list-reset pattern-matches"
                      aria-label={`${label} pattern ${index + 1} matches`}
                    >
                      {#each matched as row (row.account)}
                        <li class="caption">
                          <span class="pattern-match-account">{row.account}</span>
                          <span class="num">{fmtAmount(row.amount)}</span>
                        </li>
                      {/each}
                    </ul>
                  {:else}
                    <p class="caption">Matches no account in {taxView.ledger}.</p>
                  {/if}
                {/if}
              {/each}
              <div>
                <Button
                  variant="secondary"
                  size="sm"
                  onclick={() => {
                    patterns.value[kind].push('');
                  }}>Add {label} pattern</Button
                >
              </div>
            </div>
          </Field>
        {/each}
      </Disclosure>
    </FormStack>
  </Card>

  {#if resolved}
    <TaxRatesCard
      title="Federal rates"
      description="Brackets and the standard deduction for the year and filing status above."
      jurisdiction="federal"
      {filingStatus}
      {taxYear}
      standardDeduction={resolved.federal.standard_deduction}
      brackets={resolved.federal.brackets}
      provenance={resolved.federal.provenance}
      onSaved={reloadResolved}
    />

    {#if resolved.state}
      <TaxRatesCard
        title="{resolved.state.name} rates"
        description={resolved.state.starts_from === 'federal_taxable_income'
          ? 'Applied to federal taxable income, so the federal standard deduction is already inside the base.'
          : resolved.state.starts_from === 'gross_compensation'
            ? "Applied to gross wage and self-employment income, with no above-the-line deductions. A business loss counts as zero: it offsets neither wages nor a spouse's income."
            : 'Applied to federal AGI, which already carries the above-the-line half-SE deduction.'}
        jurisdiction={resolved.state.code}
        {filingStatus}
        {taxYear}
        standardDeduction={resolved.state.standard_deduction}
        brackets={resolved.state.brackets}
        provenance={resolved.state.provenance}
        unavailableNotice={resolved.state.available
          ? ''
          : resolved.state.reason === 'no_income_tax'
            ? `${resolved.state.name} levies no individual income tax, so nothing here affects the estimate.`
            : 'No brackets for this state and filing status. The estimate shows federal only until you enter some.'}
        available={resolved.state.available}
        onSaved={reloadResolved}
      />
    {/if}

    <PayrollRatesCard
      {taxYear}
      rates={resolved.payroll ?? {}}
      provenance={resolved.federal.provenance}
      onSaved={reloadResolved}
    />
  {/if}

  <TaxDisclaimer />
</SettingsLayout>

<style>
  .pattern-row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    gap: var(--space-2);
    align-items: center;
  }

  .account-pick {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: var(--space-2);
    padding-block: var(--space-1);
  }

  .account-pick-choice {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .pattern-matches li {
    display: flex;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .pattern-match-account {
    min-width: 0;
    overflow-wrap: anywhere;
  }
</style>
