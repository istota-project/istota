<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { latest } from '@minot/ui/ui/latest';
  import { X } from '@lucide/svelte';
  import {
    Input,
    Select,
    Card,
    Field,
    Button,
    IconButton,
    AutocompleteInput,
    FormStack,
    SettingsLayout,
  } from '@minot/ui';
  import { createDraft } from '@minot/ui/ui/draft.svelte';
  import { selectedLedger } from '$lib/money/stores/ledger';
  import { useHeaderSave } from '@minot/ui/stores/headerSave';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import TaxDisclaimer from '$lib/components/money/TaxDisclaimer.svelte';
  import TaxRatesCard from '$lib/components/money/TaxRatesCard.svelte';
  import RateProvenanceLine from '$lib/components/money/RateProvenanceLine.svelte';
  import {
    deleteTaxSchedule,
    getResolvedTaxRates,
    getTaxJurisdictions,
    getTaxSettings,
    getTaxPatterns,
    putTaxPatterns,
    getAccounts,
    type TaxPatterns,
    putTaxSchedule,
    putTaxYearRates,
    updateTaxSettings,
    type FilingStatus,
    type FilingStatusOption,
    type ResolvedRates,
    type TaxJurisdiction,
    type TaxSettings,
    type AccountRow,
  } from '$lib/money/api';
  import { displayBalance } from '$lib/money/utils/accounts';
  import { formatShare, formatWholeDollar } from '$lib/format';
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
  let accounts = $state<string[]>([]);
  let yearTotals = $state<AccountRow[] | null>(null);
  const yearTotalsLoads = latest();
  onDestroy(() => yearTotalsLoads.dispose());
  const PATTERN_KINDS = [
    { kind: 'se_income', label: 'SE income', root: 'Income:' },
    { kind: 'se_expense', label: 'SE expense', root: 'Expenses:' },
  ] as const;
  function patternProblem(values: string[]) {
    if (!values.length || values.some((value) => !value.trim())) {
      return 'Add at least one pattern, with no blank rows.';
    }
    try {
      // The server's check is Python's; this catches what a person mistypes.
      for (const value of values) {
        if (new RegExp(`^(?:${value.trim()})`).test('')) return 'This matches every account.';
      }
    } catch {
      return 'Not a valid regular expression.';
    }
    return '';
  }
  // BQL's `~` ignores case, so the preview has to as well. Call this only on
  // values patternProblem passed.
  function matchedAccounts(values: string[]) {
    const matchers = values.map((value) => new RegExp(`^(?:${value.trim()})`, 'i'));
    return (yearTotals ?? []).filter((row) => matchers.some((m) => m.test(row.account)));
  }

  /** The preview is optional; a ledger read must not block editing settings. */
  async function loadYearTotals() {
    const current = yearTotalsLoads.next();
    let rows: AccountRow[] | null = null;
    try {
      const response = await getAccounts({
        ledger: $selectedLedger || undefined,
        year: taxYear,
        yearTotals: true,
      });
      rows = response.accounts;
    } catch {
      rows = null;
    }
    // The year field fires on each keystroke, so an older reply can land last.
    if (current()) yearTotals = rows;
  }

  // Only an edited list blocks Save: a ledger with no patterns stored must
  // still be able to save its other tax settings.
  // Only a first load that failed: its empty lists must not be saved. A reload
  // failing after a save leaves a form still holding real values.
  let loadFailed = $derived(!settings && !!loadError);
  let hasPatternProblem = $derived(
    patterns.dirty && PATTERN_KINDS.some(({ kind }) => !!patternProblem(patterns.value[kind])),
  );

  // Edits are held until the app-bar Save, in the shape the endpoints take:
  // one patch for the scalar settings, one per schedule row, one for payroll.
  // An explicit `null` in a schedule patch reverts that field to the shipped
  // value; an absent key leaves it alone. `null` cannot mean both.
  let settingsPatch = $state<Partial<TaxSettings>>({});
  let schedulePatches = $state<
    Record<string, { standard_deduction?: number | null; brackets?: number[][] | null }>
  >({});
  let payrollPatch = $state<Record<string, number | null>>({});

  /** How many fields a schedule row has — reverting all of them deletes it. */
  const SCHEDULE_FIELDS = 2;

  // An unsaveable bracket table blocks the Save rather than being sent and
  // 400ing — or worse, being silently trimmed of the row that is half typed.
  let bracketProblems = $state<Record<string, string>>({});
  let hasBracketProblem = $derived(Object.values(bracketProblems).some(Boolean));

  let dirty = $derived(
    Object.keys(settingsPatch).length > 0 ||
      Object.keys(schedulePatches).length > 0 ||
      Object.keys(payrollPatch).length > 0 ||
      patterns.dirty,
  );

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
      void loadYearTotals();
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

  function scheduleKey(jurisdiction: string) {
    return `${taxYear}:${jurisdiction}:${filingStatus}`;
  }

  function editSchedule(
    jurisdiction: string,
    patch: { standard_deduction?: number | null; brackets?: number[][] | null },
  ) {
    const key = scheduleKey(jurisdiction);
    schedulePatches = {
      ...schedulePatches,
      [key]: { ...(schedulePatches[key] ?? {}), ...patch },
    };
  }

  async function save() {
    if (saving || loading || loadFailed || hasBracketProblem || hasPatternProblem) return;
    saving = true;
    try {
      // Settings first: a schedule row is keyed on year and filing status, so
      // saving a bracket before the year it belongs to would file it under the
      // old one.
      if (Object.keys(settingsPatch).length) {
        await updateTaxSettings(settingsPatch);
      }
      const year = taxYear;
      for (const [key, patch] of Object.entries(schedulePatches)) {
        // All three coordinates come off the key: a pending patch belongs to
        // the year and status it was typed under, and reading them off the live
        // values would file it under whatever was picked afterwards.
        const [patchYear, jurisdiction, patchStatus] = key.split(':');

        // Reverting *both* fields is a row delete — resolution reads "row
        // present" as "overridden", so a row of nulls would never fall back to
        // the shipped values. Reverting one is an ordinary write of an explicit
        // null, which the server merges per field; issuing a delete for that
        // case would silently drop the other field's override too.
        const reverted = Object.values(patch).filter((v) => v === null).length;
        const isFullRevert = reverted > 0 && reverted === SCHEDULE_FIELDS;
        if (isFullRevert) {
          await deleteTaxSchedule(Number(patchYear), jurisdiction, patchStatus);
        } else {
          await putTaxSchedule(Number(patchYear), jurisdiction, patchStatus, patch);
        }
      }
      if (Object.keys(payrollPatch).length) {
        await putTaxYearRates(year, payrollPatch);
      }
      if (patterns.dirty) {
        await putTaxPatterns({
          se_income: patterns.value.se_income.map((value) => value.trim()),
          se_expense: patterns.value.se_expense.map((value) => value.trim()),
        });
        patterns.reset();
      }
      settingsPatch = {};
      schedulePatches = {};
      payrollPatch = {};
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
    disabled: loading || loadFailed || hasBracketProblem || hasPatternProblem,
  }));

  onMount(() => {
    void load();
    // Suggestions are optional; a ledger read must not block editing settings.
    void getAccounts({ ledger: $selectedLedger || undefined })
      .then((response) => {
        accounts = response.accounts.map((row) => row.account);
      })
      .catch(() => {});
  });

  const PAYROLL_FIELDS = [
    { key: 'ss_wage_base', label: 'Social Security wage base', step: '1' },
    { key: 'ss_rate', label: 'Social Security rate', step: '0.0001' },
    { key: 'medicare_rate', label: 'Medicare rate', step: '0.0001' },
    { key: 'se_taxable_fraction', label: 'SE taxable fraction', step: '0.0001' },
  ];

  function payrollValue(key: string): number | string {
    if (key in payrollPatch) return payrollPatch[key] ?? '';
    return resolved?.payroll?.[key]?.value ?? '';
  }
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
            void loadYearTotals();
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
  </Card>

  <Card
    title="Last year's return"
    description="On either method, last year's tax sets this year's required payment when it is less than 90% of this year's."
  >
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
    <Field
      label="Adjusted gross income"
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
  </Card>

  <Card
    title="Accounts counted as self-employment"
    description="Each pattern is a regular expression anchored at the start of the account name, so Income:Consulting includes its subaccounts. Net SE income is the matched income minus the matched expenses."
  >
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
          <div class="vstack" style:--vstack-gap="var(--space-2)">
            {#each patterns.value[kind] as _, index (index)}
              <div class="pattern-row">
                <AutocompleteInput
                  ariaLabel={`${label} pattern ${index + 1}`}
                  bind:value={patterns.value[kind][index]}
                  options={accounts.filter((account) => account.startsWith(root))}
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
            {#if yearTotals && patterns.value[kind].length && !patternProblem(patterns.value[kind])}
              {@const matched = matchedAccounts(patterns.value[kind])}
              {#if matched.length}
                <p class="caption">Matches these accounts, with their {taxYear} totals:</p>
                <ul class="list-reset pattern-matches" aria-label={`${label} matches`}>
                  {#each matched as row (row.account)}
                    <li class="caption">
                      <span class="pattern-match-account">{row.account}</span>
                      <span>{displayBalance(row['sum(position)'], row.account)}</span>
                    </li>
                  {/each}
                </ul>
              {:else}
                <p class="caption">Matches no account with postings in {taxYear}.</p>
              {/if}
            {/if}
          </div>
        </Field>
      {/each}
    </FormStack>
  </Card>

  {#if resolved}
    <TaxRatesCard
      title="Federal rates"
      description="Brackets and the standard deduction for the year and filing status above."
      {taxYear}
      standardDeduction={resolved.federal.standard_deduction}
      brackets={resolved.federal.brackets}
      provenance={resolved.federal.provenance}
      onproblem={(p) => (bracketProblems = { ...bracketProblems, federal: p })}
      onEdit={(patch) => editSchedule('federal', patch)}
    />

    {#if resolved.state}
      <TaxRatesCard
        title="{resolved.state.name} rates"
        description={resolved.state.starts_from === 'federal_taxable_income'
          ? 'Applied to federal taxable income, so the federal standard deduction is already inside the base.'
          : resolved.state.starts_from === 'gross_compensation'
            ? "Applied to gross wage and self-employment income, with no above-the-line deductions. A business loss counts as zero: it offsets neither wages nor a spouse's income."
            : 'Applied to federal AGI, which already carries the above-the-line half-SE deduction.'}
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
        onproblem={(p) => (bracketProblems = { ...bracketProblems, state: p })}
        onEdit={(patch) => editSchedule(resolved!.state!.code, patch)}
      />
    {/if}

    <Card
      title="Payroll rates"
      description="Federal, year-keyed and the same for every filing status."
    >
      <RateProvenanceLine provenance={resolved.federal.provenance} {taxYear} />
      {#each PAYROLL_FIELDS as f (f.key)}
        <Field label={f.label}>
          <Input
            type="number"
            step={f.step}
            value={payrollValue(f.key)}
            oninput={(e) => {
              const raw = (e.currentTarget as HTMLInputElement).value;
              payrollPatch = {
                ...payrollPatch,
                [f.key]: raw.trim() === '' ? null : Number(raw),
              };
            }}
          />
          {#if resolved.payroll?.[f.key]?.overridden}
            <p class="overridden">Your value, not the shipped one.</p>
          {/if}
        </Field>
      {/each}
    </Card>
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

  .pattern-matches li {
    display: flex;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .pattern-match-account {
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .overridden {
    margin: var(--space-1) 0 0;
    font-size: var(--text-xs);
    color: var(--status-info-fg);
  }
</style>
