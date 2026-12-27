<script lang="ts">
  import {
    Alert,
    Badge,
    Button,
    Card,
    ConfirmDialog,
    DataTable,
    Field,
    FormModal,
    Input,
    type DataTableColumn,
  } from '@minot/ui';
  import { notifySuccess } from '@minot/ui/stores/notices';
  import { deleteTaxSchedule, putTaxSchedule } from '$lib/money/api';
  import type { RateProvenance, ResolvedField } from '$lib/money/api';
  import { percentText } from '$lib/money/percent';
  import { formatWholeDollar } from '$lib/format';
  import BracketEditor from './BracketEditor.svelte';
  import RateProvenanceLine from './RateProvenanceLine.svelte';

  /**
   * One rate card, used for federal and for the state: the figures the
   * estimate reads, with an Edit dialog behind them.
   *
   * A save writes only the fields that changed, for the year and filing status
   * the card shows, which may not be saved on the page yet. A cleared field
   * goes back to the shipped figure. Resolution reads "row present" as
   * "overridden", so once neither field is the user's own the row is deleted
   * rather than stored as nulls.
   */

  interface Props {
    title: string;
    description?: string;
    /** `federal` or a state code: the schedule's own key. */
    jurisdiction: string;
    taxYear: number;
    filingStatus: string;
    standardDeduction: ResolvedField<number | null>;
    brackets: ResolvedField<number[][]>;
    provenance: RateProvenance;
    /** Shown above the figures when the jurisdiction has nothing to compute. */
    unavailableNotice?: string;
    /** False for a no-tax or no-bracket state, see RateProvenanceLine. */
    available?: boolean;
    /** Re-reads the resolved rates after a write. */
    onSaved: () => void | Promise<void>;
  }

  let {
    title,
    description,
    jurisdiction,
    taxYear,
    filingStatus,
    standardDeduction,
    brackets,
    provenance,
    unavailableNotice = '',
    available = true,
    onSaved,
  }: Props = $props();

  type Bracket = { over: number; rate: number };
  const rows = $derived((brackets.value ?? []).map(([over, rate]) => ({ over, rate })));
  const overridden = $derived(standardDeduction.overridden || brackets.overridden);

  const columns: DataTableColumn<Bracket>[] = [
    { key: 'over', label: 'Income over', value: (b) => formatWholeDollar(b.over), width: '50%' },
    { key: 'rate', label: 'Rate', value: (b) => `${percentText(b.rate)}%`, width: '50%' },
  ];

  let formOpen = $state(false);
  let deduction = $state('');
  // What the editor opened with, held still while it is open: the editor
  // rebuilds its rows when the value it is given changes.
  let initial: number[][] = $state.raw([]);
  let draft: number[][] | null = $state.raw([]);
  let problem = $state('');
  let confirmRevert = $state(false);

  const deductionText = (value: number | null) => (value === null ? '' : String(value));

  function openForm() {
    deduction = deductionText(standardDeduction.value);
    initial = brackets.value ?? [];
    draft = initial;
    problem = '';
    formOpen = true;
  }

  const deductionProblem = $derived(
    deduction.trim() !== '' && !(Number(deduction) >= 0) ? 'Enter an amount of zero or more.' : '',
  );

  async function save() {
    const patch: { standard_deduction?: number | null; brackets?: number[][] | null } = {};
    const typed = deduction.trim() === '' ? null : Number(deduction);
    if (typed !== standardDeduction.value && (typed !== null || standardDeduction.overridden)) {
      patch.standard_deduction = typed;
    }
    const next = draft?.length ? draft : null;
    if (
      JSON.stringify(next ?? []) !== JSON.stringify(initial) &&
      (next !== null || brackets.overridden)
    ) {
      patch.brackets = next;
    }
    if (Object.keys(patch).length > 0) {
      const keepsDeduction =
        patch.standard_deduction === undefined
          ? standardDeduction.overridden
          : patch.standard_deduction !== null;
      const keepsBrackets =
        patch.brackets === undefined ? brackets.overridden : patch.brackets !== null;
      if (keepsDeduction || keepsBrackets) {
        await putTaxSchedule(taxYear, jurisdiction, filingStatus, patch);
      } else {
        await deleteTaxSchedule(taxYear, jurisdiction, filingStatus);
      }
      await onSaved();
      notifySuccess(`Saved ${title}`);
    }
    formOpen = false;
  }

  async function revert() {
    await deleteTaxSchedule(taxYear, jurisdiction, filingStatus);
    await onSaved();
    notifySuccess(`${title} are back to the shipped figures`);
  }
</script>

<Card {title} {description}>
  {#snippet status()}
    {#if overridden}<Badge variant="info">Edited</Badge>{/if}
  {/snippet}
  {#snippet actions()}
    {#if overridden}
      <Button variant="secondary" size="sm" onclick={() => (confirmRevert = true)}>Revert</Button>
    {/if}
    <Button variant="secondary" size="sm" onclick={openForm}>Edit</Button>
  {/snippet}

  {#if unavailableNotice}
    <Alert appearance="inline" variant={available ? 'warn' : 'info'}>{unavailableNotice}</Alert>
  {/if}

  <RateProvenanceLine {provenance} {taxYear} {available} />

  {#if standardDeduction.value !== null}
    <dl class="kv">
      <dt>Standard deduction</dt>
      <dd class="num">{formatWholeDollar(standardDeduction.value)}</dd>
    </dl>
  {/if}

  {#if rows.length > 0}
    <DataTable {columns} {rows} rowKey={(b) => b.over} label="{title}, brackets" bleed />
  {/if}
</Card>

{#if formOpen}
  <FormModal
    bind:open={formOpen}
    title="Edit {title}"
    description="For {taxYear}. Leave a figure as shipped unless your tax authority's differs."
    width="480px"
    canSubmit={!problem && !deductionProblem}
    onSubmit={save}
    onCancel={() => (formOpen = false)}
  >
    <div class="vstack">
      <Field
        wide
        label="Standard deduction"
        description="Blank uses the shipped figure."
        error={deductionProblem}
      >
        <Input
          type="number"
          prefix="$"
          value={deduction}
          oninput={(e) => (deduction = e.currentTarget.value)}
          invalid={!!deductionProblem}
        />
      </Field>
      <Field label="Brackets" wide error={problem}>
        <BracketEditor
          value={initial}
          onchange={(next) => (draft = next)}
          onproblem={(p) => (problem = p)}
        />
      </Field>
    </div>
  </FormModal>
{/if}

<ConfirmDialog
  bind:open={confirmRevert}
  title="Use the shipped figures"
  message="Are you sure you want to replace your {title} for {taxYear} with the shipped figures? The numbers you entered are deleted."
  confirmLabel="Use shipped figures"
  confirmVariant="danger"
  onConfirm={revert}
/>
