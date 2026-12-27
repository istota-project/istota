<script lang="ts">
  import { Badge, Button, Card, Field, FormGrid, FormModal, Input } from '@minot/ui';
  import { notifySuccess } from '@minot/ui/stores/notices';
  import { putTaxYearRates, type RateProvenance, type ResolvedField } from '$lib/money/api';
  import { fractionOf, percentText } from '$lib/money/percent';
  import { formatWholeDollar } from '$lib/format';
  import RateProvenanceLine from './RateProvenanceLine.svelte';

  // The federal payroll figures for one year, with an Edit dialog behind them.
  // A save writes only the figures that changed; a cleared one goes back to
  // the shipped figure.

  interface Props {
    taxYear: number;
    rates: Record<string, ResolvedField<number | null>>;
    provenance: RateProvenance;
    onSaved: () => void | Promise<void>;
  }

  let { taxYear, rates, provenance, onSaved }: Props = $props();

  const FIELDS = [
    { key: 'ss_wage_base', label: 'Social Security wage base', percent: false },
    { key: 'ss_rate', label: 'Social Security rate', percent: true },
    { key: 'medicare_rate', label: 'Medicare rate', percent: true },
    { key: 'se_taxable_fraction', label: 'Share of SE income taxed', percent: true },
  ] as const;
  type PayrollField = (typeof FIELDS)[number];

  const overridden = $derived(FIELDS.some((f) => rates[f.key]?.overridden));

  function shown(field: PayrollField): string {
    const value = rates[field.key]?.value ?? null;
    if (value === null) return '—';
    return field.percent ? `${percentText(value)}%` : formatWholeDollar(value);
  }

  function editText(field: PayrollField): string {
    const value = rates[field.key]?.value ?? null;
    if (value === null) return '';
    return field.percent ? percentText(value) : String(value);
  }

  let formOpen = $state(false);
  let draft: Record<string, string> = $state({});

  function openForm() {
    draft = Object.fromEntries(FIELDS.map((f) => [f.key, editText(f)]));
    formOpen = true;
  }

  function problem(field: PayrollField): string {
    const text = (draft[field.key] ?? '').trim();
    if (!text) return '';
    const value = Number(text);
    if (field.percent && !(value >= 0 && value <= 100)) return 'Enter 0 to 100 percent.';
    if (!field.percent && !(value >= 0)) return 'Enter an amount of zero or more.';
    return '';
  }

  async function save() {
    const patch: Record<string, number | null> = {};
    for (const field of FIELDS) {
      const text = draft[field.key].trim();
      if (text === editText(field)) continue;
      if (!text) patch[field.key] = null;
      else patch[field.key] = field.percent ? fractionOf(Number(text)) : Number(text);
    }
    if (Object.keys(patch).length > 0) {
      await putTaxYearRates(taxYear, patch);
      await onSaved();
      notifySuccess('Saved Payroll rates');
    }
    formOpen = false;
  }
</script>

<Card title="Payroll rates" description="Federal, and the same for every filing status.">
  {#snippet status()}
    {#if overridden}<Badge variant="info">Edited</Badge>{/if}
  {/snippet}
  {#snippet actions()}
    <Button variant="secondary" size="sm" onclick={openForm}>Edit</Button>
  {/snippet}

  <RateProvenanceLine {provenance} {taxYear} />

  <dl class="kv">
    {#each FIELDS as field (field.key)}
      <dt>{field.label}</dt>
      <dd>
        {shown(field)}
        {#if rates[field.key]?.overridden}<span class="caption">your figure</span>{/if}
      </dd>
    {/each}
  </dl>
</Card>

{#if formOpen}
  <FormModal
    bind:open={formOpen}
    title="Edit Payroll rates"
    description="For {taxYear}. Clear a figure to use the shipped one."
    width="480px"
    canSubmit={FIELDS.every((f) => !problem(f))}
    onSubmit={save}
    onCancel={() => (formOpen = false)}
  >
    <FormGrid min="12rem">
      {#each FIELDS as field (field.key)}
        <Field label={field.label} error={problem(field)}>
          <Input
            type="number"
            step="any"
            prefix={field.percent ? undefined : '$'}
            suffix={field.percent ? '%' : undefined}
            value={draft[field.key]}
            oninput={(e) => (draft[field.key] = e.currentTarget.value)}
            invalid={!!problem(field)}
          />
        </Field>
      {/each}
    </FormGrid>
  </FormModal>
{/if}
