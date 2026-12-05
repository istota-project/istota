<script lang="ts">
  import { onDestroy } from 'svelte';
  import {
    ApiError,
    getTaxEstimate,
    recalculateTaxEstimate,
    type RequiredAnnualPayment,
    type TaxEstimateResponse,
  } from '$lib/money/api';
  import { selectedLedger } from '$lib/money/stores/ledger';
  import { base } from '$app/paths';
  import {
    Alert,
    Card,
    EmptyState,
    Field,
    Input,
    StatTile,
    LoadState,
    Disclosure,
    Select,
    Timestamp,
  } from '@minot/ui';
  import RateProvenanceLine from '$lib/components/money/RateProvenanceLine.svelte';
  import TaxDisclaimer from '$lib/components/money/TaxDisclaimer.svelte';
  import { formatDecimal } from '$lib/format';
  import { debounce } from '@minot/ui/ui/debounce';
  import { latest } from '@minot/ui/ui/latest';

  let data = $state<TaxEstimateResponse | null>(null);
  let loading = $state(true);
  let error = $state('');

  // Editable inputs
  let method = $state('annualized');
  let w2Income = $state(0);
  let w2FedWithholding = $state(0);
  let w2StateWithholding = $state(0);
  let fedEstimatedPaid = $state(0);
  let stateEstimatedPaid = $state(0);
  let w2Months = $state(12);

  const METHOD_OPTIONS = [
    { value: 'annualized', label: 'Annualized income' },
    { value: 'safe_harbor', label: 'Safe harbor (required annual payment)' },
  ];

  const scheduleRecalc = debounce(() => void recalc(), 400);
  // The method picker recalculates at once while a debounced one may be out.
  const recalcs = latest();
  onDestroy(() => {
    scheduleRecalc.cancel();
    recalcs.dispose();
  });

  async function loadInitial() {
    recalcs.invalidate();
    loading = true;
    error = '';
    try {
      const resp = await getTaxEstimate({ ledger: $selectedLedger || undefined });
      data = resp;
      // Populate editable fields from response
      method = resp.method;
      w2Income = resp.w2_income;
      // The withholding fields are year-to-date inputs, but the response
      // carries them annualized, so they have to be un-projected to get back
      // what the user typed. The backend projects from `annualization_months`
      // (3/5/8/12) to `w2_months` capped at 12 — *not* from `quarter * 3`,
      // which only coincides in Q1 and inflated the field every other quarter.
      // It also never projects below the YTD amount, so a factor under 1 means
      // the response already is the YTD figure.
      const annualizeFactor = Math.max(1, Math.min(resp.w2_months, 12) / resp.annualization_months);
      w2FedWithholding = resp.federal_withholding / annualizeFactor;
      w2StateWithholding = resp.state_withholding / annualizeFactor;
      fedEstimatedPaid = resp.federal_estimated_paid;
      stateEstimatedPaid = resp.state_estimated_paid;
      w2Months = resp.w2_months;
    } catch (e) {
      // A missing tax config is a 404, which is the state the empty message
      // below describes rather than a failure to report — without this the
      // page showed a bare "API error: 404" and its own empty state was
      // unreachable markup.
      if (e instanceof ApiError && e.status === 404) {
        data = null;
        error = '';
      } else if (e instanceof Error) error = e.message;
      else error = 'Failed to load tax estimate';
    } finally {
      loading = false;
    }
  }

  async function recalc() {
    if (!data) return;
    const current = recalcs.next();
    error = '';
    try {
      const resp = await recalculateTaxEstimate(
        {
          method,
          w2_income: w2Income,
          w2_federal_withholding: w2FedWithholding,
          w2_state_withholding: w2StateWithholding,
          federal_estimated_paid: fedEstimatedPaid,
          state_estimated_paid: stateEstimatedPaid,
          w2_months: w2Months,
        },
        { ledger: $selectedLedger || undefined },
      );
      if (!current()) return;
      data = resp;
    } catch (e) {
      if (!current()) return;
      if (e instanceof Error) error = e.message;
      else error = 'Recalculation failed';
    }
  }

  $effect(() => {
    $selectedLedger;
    loadInitial();
  });

  const fmt = formatDecimal;

  function fmtDollar(n: number): string {
    return '$' + fmt(n);
  }

  function fmtPct(n: number): string {
    return (n * 100).toFixed(1) + '%';
  }

  // A statutory threshold in whole dollars, as the forms print it ($150,000);
  // a computed amount keeps its cents through fmtDollar.
  function fmtWholeDollar(n: number): string {
    return '$' + n.toLocaleString(undefined, { maximumFractionDigits: 0 });
  }

  // A share as the forms print it: 90%, 110%, 17.5%.
  function fmtShare(n: number): string {
    return `${Number((n * 100).toFixed(1))}%`;
  }

  let statusLabel = $derived(data ? data.filing_status_label || data.filing_status : '');
  let agiThreshold = $derived(data ? fmtWholeDollar(data.safe_harbor_agi_threshold) : '');

  // Gated on availability as well as on the backend zeroing it: a total that
  // silently exceeds the sum of its visible parts is the worst thing this page
  // could show.
  let totalQuarterly = $derived(
    data
      ? data.federal_quarterly_amount + (data.state_available ? data.state_quarterly_amount : 0)
      : 0,
  );

  let seTaxableBase = $derived(
    data ? data.se_income_annualized * (data.se_taxable_fraction || 0.9235) : 0,
  );
  let seEffectiveRate = $derived(
    data && data.se_income_annualized > 0
      ? (data.federal_total_liability +
          data.state_total_liability -
          data.federal_withholding -
          data.state_withholding) /
          data.se_income_annualized
      : 0,
  );

  // Schedule SE lines 7 to 10: the filer's own W-2 wages use up the Social
  // Security wage base first. The backend decides whose wages they are
  // (`se_ss_wages` is 0 on a joint return); this only says which applied.
  let socialSecurityNote = $derived.by(() => {
    // No SE tax (no SE income, or under the $400 floor): nothing to explain.
    if (!data || data.ss_wage_base <= 0 || data.se_tax <= 0) return '';
    const base = data.ss_wage_base;
    const own = data.se_ss_wages ?? 0;
    const left = Math.max(0, base - own);
    const parts: string[] = [];
    if (own > 0) {
      parts.push(
        `Your W-2 wages (${fmtDollar(own)}), taken to be your Social Security wages (W-2 box 3), count against the ${data.tax_year} Social Security wage base (${fmtDollar(base)}) first, leaving ${fmtDollar(left)} for SE income.`,
      );
    }
    if (seTaxableBase > 0 && left === 0) {
      parts.push('SE income pays only the 2.9% Medicare rate.');
    } else if (seTaxableBase > left) {
      parts.push(
        own > 0
          ? 'SE income above that pays only the 2.9% Medicare rate.'
          : `Social Security applies only up to the ${data.tax_year} wage base (${fmtDollar(base)}); income above that pays only the 2.9% Medicare rate.`,
      );
    }
    if (data.filing_status === 'mfj' && data.w2_income_annualized > 0) {
      parts.push(
        "On a joint return the W-2 wages are taken to be your spouse's, so they leave the Social Security base for SE income whole. If some of them are yours, this can overstate SE tax.",
      );
    }
    return parts.join(' ');
  });

  let totalGrossIncome = $derived(data ? data.se_income_annualized + data.w2_income_annualized : 0);
  let effectiveTaxRate = $derived(
    data && totalGrossIncome > 0
      ? (data.federal_total_liability + data.state_total_liability) / totalGrossIncome
      : 0,
  );

  // Whether to render the state column, cards and rows at all. Not a zero: a
  // zero is a computed result, and a user in Texas — or one who has not picked
  // a state — should not be looking at a state tax row.
  let showState = $derived(!!data && data.state_available);

  // The state is selected but produced no figures. Distinct from "no state",
  // which shows nothing, because this one is actionable.
  let stateNotice = $derived.by(() => {
    if (!data || !data.state || data.state_available) return '';
    if (data.state_unavailable_reason === 'no_income_tax') {
      return `${data.state_name} levies no individual income tax, so this estimate is federal only.`;
    }
    if (data.state_unavailable_reason === 'no_brackets') {
      return `No tax brackets for ${data.state_name || data.state} for ${data.tax_year}. This estimate is federal only until you enter them in settings.`;
    }
    return `${data.state} is not a state we recognise, so this estimate is federal only.`;
  });

  // Last year's side of the required annual payment, keyed on no prior-year
  // AGI, assumed 110%. Said here because it can set the figure the user is
  // about to pay, on either method.
  let priorAgiMissing = $derived(
    !!data && data.safe_harbor_multiplier !== null && data.prior_year_agi === null,
  );
  let safeHarborPct = $derived(Math.round((data?.safe_harbor_multiplier ?? 1) * 100));

  // The state's own rule as applied (#1075); null with no state column.
  let stateRule = $derived(showState ? (data?.state_safe_harbor ?? null) : null);
  let stateName = $derived(data ? data.state_name || data.state || 'State' : 'State');

  let showPriorYearRow = $derived(
    !!data &&
      (data.federal_required_annual_payment.prior_year !== null ||
        (showState &&
          (data.state_required_annual_payment.prior_year !== null ||
            data.state_required_annual_payment.prior_year_excluded))),
  );

  // Which side of Form 1040-ES line 12c applied, in words, at the
  // jurisdiction's own shares.
  function paymentSideNote(name: string, rap: RequiredAnnualPayment, hasPriorOption: boolean) {
    const current = fmtShare(rap.current_share);
    if (rap.prior_year === null || rap.prior_share === null) {
      if (rap.prior_year_excluded) {
        return `${name}: last year's tax cannot be used, so it is ${current} of this year's tax.`;
      }
      if (!hasPriorOption) {
        return `${name}: it is ${current} of this year's tax, since there is no prior-year option.`;
      }
      return `${name}: no prior-year tax is entered, so it is ${current} of this year's tax.`;
    }
    const prior = fmtShare(rap.prior_share);
    if (rap.basis === 'prior_year') {
      return `${name}: ${prior} of last year's tax (${fmtDollar(rap.prior_year)}) applies, since it is less than ${current} of this year's (${fmtDollar(rap.current_year)}).`;
    }
    return `${name}: ${current} of this year's tax (${fmtDollar(rap.current_year)}) applies, since it is not more than ${prior} of last year's (${fmtDollar(rap.prior_year)}).`;
  }

  // What the state's rule is, in place of the old "the federal rule is
  // applied" sentence. Unbundled, it says that is what happened.
  let stateRuleText = $derived.by(() => {
    if (!data || !stateRule) return '';
    const rule = stateRule;
    const name = stateName;
    if (!rule.bundled) {
      const notice = `${name}'s own rule is not bundled, so the federal rule is applied to its tax.`;
      return rule.omitted_reason ? `${notice} ${rule.omitted_reason}` : notice;
    }
    const parts: string[] = [];
    let summary = `${name}'s own rule is ${fmtShare(rule.current_year_share)} of this year's tax`;
    if (rule.has_prior_year_option && rule.prior_year_share !== null) {
      summary += ` or ${fmtShare(rule.prior_year_share)} of last year's`;
      if (rule.higher_share !== null && rule.higher_when_agi_over !== null) {
        const basis = rule.agi_basis === 'state' ? name : 'federal';
        summary += `, ${fmtShare(rule.higher_share)} when last year's ${basis} AGI was over ${fmtWholeDollar(rule.higher_when_agi_over)}`;
      }
      parts.push(`${summary}.`);
    } else {
      parts.push(`${summary}.`, `${name} has no prior-year option.`);
    }
    const excludedAt = rule.excluded_when_current_agi_at_least;
    if (excludedAt !== null) {
      // Measured on the projected state starting income, the only current-year
      // state AGI the estimate has.
      const over = data.state_agi >= excludedAt;
      parts.push(
        `Last year's tax cannot be used once this year's ${name} AGI is ${fmtWholeDollar(excludedAt)} or more. This estimate takes it to be the ${name} starting income, projected at ${fmtDollar(data.state_agi)}, so last year's tax ${over ? 'cannot' : 'can'} be used.`,
      );
    }
    if (rule.agi_basis === 'state' && rule.agi_source === 'federal') {
      parts.push(`Last year's ${name} AGI is not entered, so federal AGI is used for it.`);
    }
    return parts.join(' ');
  });

  // The state-side twin of priorAgiMissing: no AGI on the rule's basis, so
  // the higher share was taken.
  let stateAgiNotice = $derived.by(() => {
    const rule = stateRule;
    if (!rule || !rule.agi_assumed || rule.higher_share === null) return '';
    const basis = rule.agi_basis === 'state' ? `${stateName} ` : '';
    let text = `Last year's ${basis}adjusted gross income is not entered, so ${stateName}'s required annual payment counts ${fmtShare(rule.higher_share)} of last year's state tax.`;
    if (rule.higher_when_agi_over !== null && rule.prior_year_share !== null) {
      text += ` If it was ${fmtWholeDollar(rule.higher_when_agi_over)} or less, ${fmtShare(rule.prior_year_share)} is enough.`;
    }
    return text;
  });

  // Schedule AI line 20 for the state, where its share is not the federal 90%.
  let stateApplicablePercentages = $derived.by(() => {
    if (!data || !showState) return '';
    const share = data.state_required_annual_payment.current_share;
    const schedule = data.state_installment_schedule;
    if (Math.abs(share - 0.9) < 1e-9 || schedule.length !== 4) return '';
    const pcts = schedule.map((cumulative) => fmtShare(share * cumulative));
    return `For ${stateName}, whose current-year share is ${fmtShare(share)}, they are ${pcts.slice(0, 3).join(', ')} or ${pcts[3]} of the annualized tax.`;
  });

  let stateColumnLabel = $derived(data && data.state ? `State (${data.state})` : 'State');

  // Colorado and Iowa apply their rate to federal *taxable* income, so both
  // "AGI" as a row label and "QBI does not apply" are false for them — the QBI
  // deduction is already inside their base. The settings card branches on this;
  // the breakdown did not.
  let stateStartsFromTaxable = $derived(data?.state_starts_from === 'federal_taxable_income');
  let stateBasisLabel = $derived(
    data?.state_starts_from === 'federal_taxable_income'
      ? 'federal taxable income'
      : data?.state_starts_from === 'gross_compensation'
        ? 'gross compensation'
        : '',
  );

  // The schedule in force, described rather than assumed. California's
  // 30/40/0/30 used to be stated here as though it were everyone's.
  let installmentDescription = $derived.by(() => {
    const schedule = data?.state_installment_schedule ?? [];
    if (schedule.length !== 4) return '';
    const equal = schedule.every((v, i) => Math.abs(v - (i + 1) * 0.25) < 0.0001);
    if (equal)
      return `${data?.state_name || 'State'} installments are 25% each quarter, like federal.`;
    const perQuarter = schedule.map((v, i) => Math.round((v - (i ? schedule[i - 1] : 0)) * 100));
    return `${data?.state_name || 'State'} uses a ${perQuarter.join('/')} schedule (Apr/Jun/Sep/Jan) rather than equal quarters.`;
  });
</script>

{#snippet shareCell(amount: number, share: number | null)}
  <span class="breakdown-val num"
    >{fmtDollar(amount)}{#if share !== null}<span class="share caption">{fmtShare(share)}</span
      >{/if}</span
  >
{/snippet}

{#snippet priorYearCell(rap: RequiredAnnualPayment, hasPriorOption: boolean)}
  {#if rap.prior_year !== null}
    {@render shareCell(rap.prior_year, rap.prior_share)}
  {:else if rap.prior_year_excluded}
    <span class="breakdown-val num dim">Not available</span>
  {:else if !hasPriorOption}
    <span class="breakdown-val num"></span>
  {:else}
    <span class="breakdown-val num dim">not entered</span>
  {/if}
{/snippet}

<div class="tax-content">
  <!-- A failed recalculation keeps the estimate, with its message above it. -->
  <LoadState {loading} error={data ? null : error} empty={!data}>
    {#snippet emptyState()}
      <EmptyState actionLabel="Set up taxes" actionHref="{base}/money/settings/taxes">
        No tax configuration found. Set your filing status, year and state to see estimates.
      </EmptyState>
    {/snippet}
    {#if data}
      {#if error}
        <div class="error-msg">{error}</div>
      {/if}

      {#if stateNotice}
        <Alert appearance="inline" variant="info" class="page-notice">
          {stateNotice}
          {#if data.state_unavailable_reason === 'no_brackets'}
            <a href="{base}/money/settings/taxes">Add them</a>
          {/if}
        </Alert>
      {/if}

      {#if priorAgiMissing}
        <Alert appearance="inline" variant="warn" class="page-notice">
          Last year's adjusted gross income is not entered, so the required annual payment counts
          110% of last year's tax. If it was {agiThreshold} or less, 100% is enough.
          <a href="{base}/money/settings/taxes">Enter it</a>
        </Alert>
      {/if}

      {#if stateAgiNotice}
        <Alert appearance="inline" variant="warn" class="page-notice">
          {stateAgiNotice}
          <a href="{base}/money/settings/taxes">Enter it</a>
        </Alert>
      {/if}

      <div class="tax-layout">
        <!-- Inputs -->
        <section class="input-section">
          <h2 class="title-section">Inputs</h2>
          <Card as="div" padding="sm" class="input-card">
            <Field label="Method">
              <Select
                fullWidth
                value={method}
                options={METHOD_OPTIONS}
                onValueChange={(v: string) => {
                  method = v;
                  void recalc();
                }}
              />
            </Field>

            <Field label="W-2 income YTD">
              <Input
                type="number"
                bind:value={w2Income}
                oninput={scheduleRecalc}
                prefix="$"
                class="num"
              />
            </Field>

            <Field label="Federal withholding YTD">
              <Input
                type="number"
                bind:value={w2FedWithholding}
                oninput={scheduleRecalc}
                prefix="$"
                class="num"
              />
            </Field>

            <Field label="State withholding YTD">
              <Input
                type="number"
                bind:value={w2StateWithholding}
                oninput={scheduleRecalc}
                prefix="$"
                class="num"
              />
            </Field>

            <Field label="W-2 employment months">
              <Input
                type="number"
                min="1"
                max="12"
                bind:value={w2Months}
                oninput={scheduleRecalc}
                suffix="of 12"
                class="num"
              />
            </Field>

            <Field label="Federal estimated paid">
              <Input
                type="number"
                bind:value={fedEstimatedPaid}
                oninput={scheduleRecalc}
                prefix="$"
                class="num"
              />
            </Field>

            <Field label="State estimated paid">
              <Input
                type="number"
                bind:value={stateEstimatedPaid}
                oninput={scheduleRecalc}
                prefix="$"
                class="num"
              />
            </Field>
          </Card>

          <div class="input-meta caption">
            <span>Q{data.quarter} {data.tax_year}</span>
            <span>{statusLabel}</span>
            <span
              >{data.quarters_remaining} quarter{data.quarters_remaining !== 1 ? 's' : ''} remaining</span
            >
          </div>
        </section>

        <!-- Results -->
        <section class="results-section">
          <h2 class="title-section">Estimate</h2>

          <div class="summary-cards">
            <StatTile
              label="Federal due"
              surface
              borderColor="var(--border-default)"
              valueSize="var(--text-base)"
            >
              {fmtDollar(data.federal_quarterly_amount)}
            </StatTile>
            {#if showState}
              <StatTile
                label="{data.state_name || 'State'} due"
                surface
                borderColor="var(--border-default)"
                valueSize="var(--text-base)"
              >
                {fmtDollar(data.state_quarterly_amount)}
              </StatTile>
            {/if}
            <!-- The total is ranked above its parts by a stronger outline, which
                 is why the border is a per-tile colour rather than baked in. -->
            <StatTile
              label="Total due this quarter"
              surface
              borderColor="var(--text-dim)"
              valueSize="var(--text-base)"
            >
              {fmtDollar(totalQuarterly)}
            </StatTile>
          </div>

          <div class="breakdown-table">
            <div class="record-header micro-label">
              <span class="breakdown-label"></span>
              <span class="breakdown-val num">Federal</span>
              {#if showState}<span class="breakdown-val num">{stateColumnLabel}</span>{/if}
            </div>

            <div class="record-group micro-label">Income</div>
            <div class="record-row record-row--tree">
              <span class="breakdown-label"
                >SE income (net, through <Timestamp
                  value={data.se_income_through}
                  options={{ month: 'short', day: 'numeric' }}
                  title={false}
                />)</span
              >
              <span class="breakdown-val num">{fmtDollar(data.se_income_ytd)}</span>
              {#if showState}<span class="breakdown-val num"></span>{/if}
            </div>
            {#if data.se_income_in_progress}
              <div class="record-row record-row--tree">
                <span class="breakdown-label"
                  ><Timestamp
                    value={data.se_income_in_progress.through}
                    options={{ month: 'long' }}
                    title={false}
                  /> to date (net)
                  <span class="caption">not yet in the projection</span>
                </span>
                <span class="breakdown-val num dim"
                  >{fmtDollar(data.se_income_in_progress.amount)}</span
                >
                {#if showState}<span class="breakdown-val num"></span>{/if}
              </div>
            {/if}
            <div class="record-row record-row--tree">
              <span class="breakdown-label"
                >SE income (annualized)
                <span class="caption"
                  >× 12/{data.annualization_months} from Jan{#if data.annualization_months > 1}–<Timestamp
                      value={data.se_income_through}
                      options={{ month: 'short' }}
                      title={false}
                    />{/if}</span
                >
              </span>
              <span class="breakdown-val num">{fmtDollar(data.se_income_annualized)}</span>
              {#if showState}<span class="breakdown-val num"
                  >{fmtDollar(data.se_income_annualized)}</span
                >{/if}
            </div>
            <div class="record-row record-row--tree">
              <span class="breakdown-label">W-2 income (annualized)</span>
              <span class="breakdown-val num">{fmtDollar(data.w2_income_annualized)}</span>
              {#if showState}<span class="breakdown-val num"
                  >{fmtDollar(data.w2_income_annualized)}</span
                >{/if}
            </div>
            <Disclosure class="info-panel" summary="How income is annualized">
              <p class="caption">
                For Q{data.quarter}, the IRS period is the first {data.annualization_period_months} months
                of the year (Form 2210). Net SE income is revenue minus the configured SE expenses, through
                <Timestamp value={data.se_income_through} title={false} />. It is multiplied by 12/{data.annualization_months}
                to project a full year.
                {#if data.annualization_months < data.annualization_period_months}
                  This projection uses a shorter span than the IRS period. It uses completed months
                  where available, with January as the minimum span, so an incomplete month is not
                  normally scaled as a full month.
                {/if}
                {#if data.w2_months < 12}
                  W-2 income is projected from those {data.annualization_months} months to
                  {data.w2_months} months of employment (the job ending early), and never falls below
                  the amount already earned.
                {:else}
                  W-2 income is projected from the same {data.annualization_months} months to a full year.
                {/if}
              </p>
            </Disclosure>

            <div class="record-group micro-label">Self-employment tax</div>
            <div class="record-row record-row--tree">
              <span class="breakdown-label">SE tax</span>
              <span class="breakdown-val num">{fmtDollar(data.se_tax)}</span>
              {#if showState}<span class="breakdown-val num dim">n/a</span>{/if}
            </div>
            <div class="record-row record-row--tree">
              <span class="breakdown-label">Half SE deduction</span>
              <span class="breakdown-val num">{fmtDollar(data.half_se_deduction)}</span>
              {#if showState}<span class="breakdown-val num dim">n/a</span>{/if}
            </div>
            {#if data.additional_medicare_tax > 0}
              <div class="record-row record-row--tree">
                <span class="breakdown-label">Additional Medicare tax (0.9%)</span>
                <span class="breakdown-val num">{fmtDollar(data.additional_medicare_tax)}</span>
                {#if showState}<span class="breakdown-val num dim">n/a</span>{/if}
              </div>
            {/if}
            <Disclosure class="info-panel" summary="How SE tax works">
              <p class="caption">
                SE tax is 15.3% (12.4% Social Security + 2.9% Medicare) on {fmtPct(
                  data.se_taxable_fraction,
                )} of net SE income. The taxable base is {fmtDollar(seTaxableBase)}.
                {#if seTaxableBase > 0 && seTaxableBase < 400}
                  Under $400 of net earnings there is no SE tax.
                {/if}
                {socialSecurityNote}
                Half of SE tax ({fmtDollar(data.half_se_deduction)}) is an above-the-line deduction
                that reduces AGI.
                {#if data.additional_medicare_tax > 0}
                  An additional 0.9% Medicare tax applies to combined earned income (W-2 + SE) above
                  the filing-status threshold.
                {/if}
              </p>
            </Disclosure>

            <div class="record-group micro-label">Tax calculation</div>
            <div class="record-row record-row--tree">
              <span class="breakdown-label"
                >AGI{#if showState && stateBasisLabel}<span class="basis-note caption">
                    · state basis: {stateBasisLabel}</span
                  >{/if}</span
              >
              <span class="breakdown-val num">{fmtDollar(data.federal_agi)}</span>
              {#if showState}<span class="breakdown-val num">{fmtDollar(data.state_agi)}</span>{/if}
            </div>
            <div class="record-row record-row--tree">
              <span class="breakdown-label">Standard deduction</span>
              <span class="breakdown-val num">{fmtDollar(data.federal_standard_deduction)}</span>
              {#if showState}<span class="breakdown-val num"
                  >{fmtDollar(data.state_standard_deduction)}</span
                >{/if}
            </div>
            {#if showState && data.state_personal_exemption > 0}
              <!-- Illinois, Indiana and Michigan carry an exemption instead of a
                   standard deduction. Without this row the gap between AGI and
                   taxable income has nothing explaining it. -->
              <div class="record-row record-row--tree">
                <span class="breakdown-label">Personal exemption</span>
                <span class="breakdown-val num dim">n/a</span>
                <span class="breakdown-val num">{fmtDollar(data.state_personal_exemption)}</span>
              </div>
            {/if}
            {#if data.qbi_deduction > 0}
              <div class="record-row record-row--tree">
                <span class="breakdown-label">QBI deduction</span>
                <span class="breakdown-val num">{fmtDollar(data.qbi_deduction)}</span>
                {#if showState}
                  <!-- Already inside the base for a federal-taxable-income state,
                       rather than excluded from it. -->
                  <span class="breakdown-val num dim"
                    >{stateStartsFromTaxable ? 'included' : 'n/a'}</span
                  >
                {/if}
              </div>
            {/if}
            <div class="record-row record-row--tree">
              <span class="breakdown-label">Taxable income</span>
              <span class="breakdown-val num">{fmtDollar(data.federal_taxable_income)}</span>
              {#if showState}<span class="breakdown-val num"
                  >{fmtDollar(data.state_taxable_income)}</span
                >{/if}
            </div>
            <div class="record-row record-row--tree">
              <span class="breakdown-label">Income tax</span>
              <span class="breakdown-val num">{fmtDollar(data.federal_tax)}</span>
              {#if showState}<span class="breakdown-val num">{fmtDollar(data.state_tax)}</span>{/if}
            </div>
            <div class="record-row record-row--tree highlight">
              <span class="breakdown-label">Total liability</span>
              <span class="breakdown-val num">{fmtDollar(data.federal_total_liability)}</span>
              {#if showState}<span class="breakdown-val num"
                  >{fmtDollar(data.state_total_liability)}</span
                >{/if}
            </div>
            <div class="record-row record-row--tree">
              <span class="breakdown-label">Effective tax rate</span>
              <span class="breakdown-val num combined">{fmtPct(effectiveTaxRate)}</span>
            </div>
            <Disclosure class="info-panel" summary="How tax liability is computed">
              <p class="caption">
                AGI = annualized SE income + annualized W-2 income - half SE deduction. Federal
                taxable income = AGI - standard deduction ({fmtDollar(
                  data.federal_standard_deduction,
                )})
                {#if data.qbi_deduction > 0}
                  - QBI deduction ({fmtDollar(data.qbi_deduction)}, which is at most 20% of
                  qualified business income under Section 199A: net SE income less the half SE
                  deduction)
                {/if}. Federal income tax is computed using the progressive {data.tax_year} brackets for
                {statusLabel.toLowerCase()}. Federal total liability includes both income tax and SE
                tax.
                {#if showState}
                  {#if stateStartsFromTaxable}
                    {data.state_name} applies its rate to federal taxable income, so the federal standard
                    deduction and the QBI deduction are both already inside its base and it has no deduction
                    of its own.
                  {:else if data.state_starts_from === 'gross_compensation'}
                    {data.state_name} taxes gross wage and self-employment income under its own rules:
                    no standard deduction, no personal exemption, and no above-the-line deductions.
                  {:else if data.state_personal_exemption > 0}
                    {data.state_name} uses its own rate and a personal exemption of {fmtDollar(
                      data.state_personal_exemption,
                    )} rather than a standard deduction; the QBI deduction does not reduce its taxable
                    income.
                  {:else}
                    {data.state_name} uses its own brackets and a standard deduction of {fmtDollar(
                      data.state_standard_deduction,
                    )}; the QBI deduction does not reduce its taxable income.
                  {/if}
                {/if}
              </p>
            </Disclosure>

            <div class="record-group micro-label">Required annual payment</div>
            <div class="record-row record-row--tree">
              <span class="breakdown-label">This year's tax</span>
              {@render shareCell(
                data.federal_required_annual_payment.current_year,
                data.federal_required_annual_payment.current_share,
              )}
              {#if showState}{@render shareCell(
                  data.state_required_annual_payment.current_year,
                  data.state_required_annual_payment.current_share,
                )}{/if}
            </div>
            {#if showPriorYearRow}
              <div class="record-row record-row--tree">
                <span class="breakdown-label">Last year's tax</span>
                {@render priorYearCell(data.federal_required_annual_payment, true)}
                {#if showState}{@render priorYearCell(
                    data.state_required_annual_payment,
                    stateRule?.has_prior_year_option ?? true,
                  )}{/if}
              </div>
            {/if}
            <div class="record-row record-row--tree highlight">
              <span class="breakdown-label"
                >Required annual payment <span class="caption">the smaller</span></span
              >
              <span class="breakdown-val num"
                >{fmtDollar(data.federal_required_annual_payment.amount)}</span
              >
              {#if showState}<span class="breakdown-val num"
                  >{fmtDollar(data.state_required_annual_payment.amount)}</span
                >{/if}
            </div>
            <Disclosure class="info-panel" summary="How the required annual payment is chosen">
              <p class="caption">
                The required annual payment is what withholding and estimated tax have to reach to
                avoid the federal underpayment penalty: the smaller of 90% of this year's projected
                tax and {safeHarborPct}% of last year's tax (Form 1040-ES, line 12c). With no
                prior-year tax entered, it is 90% of this year's tax alone.
                {#if data.safe_harbor_multiplier !== null}
                  {#if data.prior_year_agi === null}
                    Last year's AGI is not entered, so 110% is assumed.
                  {:else if safeHarborPct > 100}
                    It is 110% because last year's AGI was over {agiThreshold}.
                  {:else}
                    It is 100% because last year's AGI was {agiThreshold} or less.
                  {/if}
                {/if}
              </p>
              <p class="caption">
                {paymentSideNote('Federal', data.federal_required_annual_payment, true)}
                {#if showState}
                  {paymentSideNote(
                    stateName,
                    data.state_required_annual_payment,
                    stateRule?.has_prior_year_option ?? true,
                  )}
                  {stateRuleText}
                {/if}
              </p>
            </Disclosure>

            <div class="record-group micro-label">Credits and payments</div>
            <div class="record-row record-row--tree">
              <span class="breakdown-label">Withholding (annualized)</span>
              <span class="breakdown-val num">{fmtDollar(data.federal_withholding)}</span>
              {#if showState}<span class="breakdown-val num"
                  >{fmtDollar(data.state_withholding)}</span
                >{/if}
            </div>
            <div class="record-row record-row--tree">
              <span class="breakdown-label">Estimated payments made</span>
              <span class="breakdown-val num">{fmtDollar(data.federal_estimated_paid)}</span>
              {#if showState}<span class="breakdown-val num"
                  >{fmtDollar(data.state_estimated_paid)}</span
                >{/if}
            </div>
            <div class="record-row record-row--tree highlight">
              <span class="breakdown-label">Net due</span>
              <span class="breakdown-val num">{fmtDollar(data.federal_net_due)}</span>
              {#if showState}<span class="breakdown-val num">{fmtDollar(data.state_net_due)}</span
                >{/if}
            </div>
            <div class="record-row result">
              <span class="breakdown-label">Due this quarter (Q{data.quarter})</span>
              <span class="breakdown-val num">{fmtDollar(data.federal_quarterly_amount)}</span>
              {#if showState}<span class="breakdown-val num"
                  >{fmtDollar(data.state_quarterly_amount)}</span
                >{/if}
            </div>
            <Disclosure class="info-panel" summary="How the quarterly amount is determined">
              <p class="caption">
                {#if data.method !== 'safe_harbor'}
                  Each installment is worked through this quarter as the smaller of two amounts
                  (Form 2210, Schedule AI): the annualized installment, 22.5%, 45%, 67.5% or 90% of
                  the annualized tax, and the regular installment, 25% a quarter of the required
                  annual payment. Withholding counts as paid in equal parts on each due date, and
                  estimated payments already made are subtracted.
                  {#if showState}{installmentDescription} {stateApplicablePercentages}{/if} This estimate
                  projects the year from the income to date, so the annualized tax and this year's side
                  of the required annual payment are the same projection, and the annualized installment
                  never comes out below the regular one. This method therefore asks the same quarterly
                  amount as safe harbor and differs only in Net due. If you expect less income for the
                  rest of the year, the required annual payment, and with it this installment, can be
                  lower than shown. Net due is the projected balance at filing: total liability less annualized
                  withholding and the estimated payments already made.
                {:else}
                  Safe harbor pays the required annual payment in four equal installments, less
                  annualized withholding. Net due also subtracts the estimated payments already
                  made.
                  {#if showState}{installmentDescription}{/if}
                  {#if data.federal_required_annual_payment.basis === 'prior_year'}
                    Paid on time, last year's figure avoids the federal underpayment penalty however
                    this year's income turns out.
                  {:else}
                    90% of this year's projected tax avoids the federal underpayment penalty only
                    while the projection holds: if this year's tax turns out higher, so does the
                    required payment{#if data.federal_required_annual_payment.prior_year !== null},
                      up to last year's figure{/if}.
                  {/if}
                {/if}
              </p>
              {#if data.se_income_annualized > 0}
                <p class="caption">
                  The SE income bears an effective marginal rate of ~{fmtPct(seEffectiveRate)} when stacked
                  on top of W-2 income, because it's taxed at the household's marginal bracket (not starting
                  from zero).
                </p>
              {/if}
            </Disclosure>
          </div>

          <div class="provenance-footnote">
            <p class="micro-label">Where these rates come from</p>
            <div class="prov-block">
              <span class="prov-label">Federal</span>
              <RateProvenanceLine provenance={data.federal_rates} taxYear={data.tax_year} />
            </div>
            {#if data.state_rates && data.state}
              <div class="prov-block">
                <span class="prov-label">{data.state_name || data.state}</span>
                <RateProvenanceLine
                  provenance={data.state_rates}
                  taxYear={data.tax_year}
                  available={data.state_available}
                />
              </div>
            {/if}
            {#if stateRule?.provenance}
              <div class="prov-block">
                <span class="prov-label">{stateName} safe-harbor rule</span>
                <RateProvenanceLine provenance={stateRule.provenance} taxYear={data.tax_year} />
              </div>
            {/if}
            <p class="settings-link">
              <a href="{base}/money/settings/taxes">Override any of these in settings</a>
            </p>
          </div>

          <TaxDisclaimer />
        </section>
      </div>
    {/if}
  </LoadState>
</div>

<style>
  /* A growing column so the whole-pane states (`.center-msg`) center in the
	   section body rather than sitting against the top edge. */
  .tax-content {
    padding: var(--space-4);
    display: flex;
    flex-direction: column;
    flex: 1 0 auto;
  }

  /* An empty state measures its own distance from the bar above it. */
  .tax-content:has(> :global(.empty-state)) {
    padding-top: 0;
  }

  .tax-layout {
    display: grid;
    grid-template-columns: 280px 1fr;
    gap: var(--space-3);
    align-items: start;
  }

  section h2 {
    margin: 0 0 var(--space-2) var(--space-1);
  }

  /* Inputs */
  .input-section :global(.input-card) {
    gap: var(--space-2);
  }

  .input-meta {
    display: flex;
    gap: var(--space-3);
    margin-top: var(--space-1);
    padding: 0 var(--space-1);
  }

  /* Summary cards */
  .summary-cards {
    display: flex;
    gap: var(--space-3);
    margin-bottom: var(--space-4);
  }

  /* The tiles are `StatTile`; only their share of the row is this page's.
     :global because the children are components now, and Svelte prunes a
     selector whose subject it cannot see — silently. Scoped under the row, so
     it is placement rather than a leak. */
  .summary-cards > :global(*) {
    flex: 1;
  }

  /* Breakdown table */
  .breakdown-table {
    background: var(--surface-card);
    border: 1px solid var(--border-default);
    border-radius: var(--radius-card);
    overflow: hidden;
  }

  /* Not tappable rows, so the record row's hover fill and rounded corners go:
     the table draws its own card. */
  .breakdown-table .record-row {
    background: none;
    border-radius: 0;
  }

  .highlight {
    font-weight: var(--weight-semibold);
  }

  .breakdown-table .result {
    font-weight: var(--weight-semibold);
    background: var(--surface-raised);
  }

  /* One column gap for the header, tree and result rows, so the fixed-width
     figures line up whether or not the state column is shown. */
  .breakdown-table .record-header,
  .breakdown-table .record-row {
    gap: var(--space-1);
  }

  .breakdown-label {
    flex: 1;
    color: var(--text-secondary);
  }

  .breakdown-val {
    width: 8rem;
  }

  .breakdown-val.dim {
    color: var(--text-dim);
  }

  /* The share a required-payment figure was taken at, under the figure. */
  .breakdown-val .share {
    display: block;
    font-weight: var(--weight-regular);
  }

  .breakdown-val.combined {
    width: 16rem;
    color: var(--text-muted);
  }

  /* Info panels */
  .tax-content :global(.info-panel) {
    padding: var(--space-2) var(--space-3);
    border-top: 1px solid var(--border-subtle);
  }

  .tax-content :global(.info-panel p) {
    margin: 0;
    line-height: var(--leading-normal);
  }

  .tax-content :global(.page-notice) {
    margin-bottom: var(--space-3);
  }

  .provenance-footnote {
    margin-top: var(--space-3);
    margin-bottom: var(--space-3);
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }

  .prov-block {
    display: flex;
    flex-direction: column;
  }

  .prov-label {
    font-size: var(--text-xs);
    font-weight: var(--weight-semibold);
    color: var(--text-secondary);
  }

  .settings-link {
    margin: 0;
    font-size: var(--text-xs);
  }

  /* In-app cross-references, so the interactive blue rather than the amber
     of a content link (web/AGENTS.md, Color). */
  .settings-link a,
  .tax-content :global(.page-notice a) {
    color: var(--accent-blue);
  }

  /* 640px, the app's narrow breakpoint, rather than a one-off 720px. */
  @media (max-width: 640px) {
    .tax-layout {
      grid-template-columns: 1fr;
    }

    .summary-cards {
      flex-direction: column;
    }

    .breakdown-val {
      width: 6rem;
    }
  }
</style>
