<script lang="ts">
  import {
    AutocompleteInput,
    Checkbox,
    Field,
    FormGrid,
    FormModal,
    Input,
    Select,
    TextArea,
  } from '@minot/ui';
  import { createDraft } from '@minot/ui/ui/draft.svelte';
  import {
    createMedication,
    updateMedication,
    type Medication,
    type MedicationCategory,
  } from '$lib/api';
  import {
    CATEGORY_OPTIONS,
    FREQUENCY_SUGGESTIONS,
    ROUTE_OPTIONS,
    emptyMedicationForm,
    medicationFields,
    medicationToForm,
  } from '$lib/health/medications';

  interface Props {
    open: boolean;
    /** The medication being edited, or null to add one. */
    medication: Medication | null;
    onSaved: () => unknown;
  }

  let { open = $bindable(), medication, onSaved }: Props = $props();

  const draft = createDraft(emptyMedicationForm());
  let endDateError = $state('');

  $effect.pre(() => {
    if (!open) return;
    draft.reset(medication ? medicationToForm(medication) : emptyMedicationForm());
    endDateError = '';
  });

  // A route whose stored value is not one of the choices is kept selectable,
  // so opening the form never rewrites it to the first option.
  const routeOptions = $derived(
    ROUTE_OPTIONS.some((o) => o.value === draft.value.route)
      ? ROUTE_OPTIONS
      : [...ROUTE_OPTIONS, { value: draft.value.route, label: draft.value.route }],
  );

  // Prescriber and pharmacy mean nothing for a supplement, but a value already
  // stored stays visible and editable.
  const showPrescribing = $derived(
    draft.value.category !== 'supplement' ||
      (medication !== null && !!(draft.value.prescriber || draft.value.pharmacy)),
  );

  function setActive(checked: boolean) {
    // Taking it again undoes the stop, and the stop date with it; a planned end
    // can be entered again afterwards.
    if (checked) {
      draft.value.end_date = '';
      endDateError = '';
    }
  }

  async function save() {
    const form = draft.value;
    if (!medication) {
      const { active: _active, end_date: _end, ...entered } = form;
      if (form.category === 'supplement') {
        entered.prescriber = '';
        entered.pharmacy = '';
      }
      await createMedication({ ...medicationFields(entered), name: form.name.trim() });
      await onSaved();
      return;
    }
    // Stopping here is a stop with a date, the same as Stop on the page. A row
    // stored stopped with no date is left alone; only turning it off asks.
    if (medication.active && !form.active && !form.end_date) {
      endDateError = 'Enter the date you stopped taking it.';
      return false;
    }
    const patch = medicationFields(draft.changed());
    if (Object.keys(patch).length === 0) return;
    await updateMedication(medication.id, patch);
    await onSaved();
  }
</script>

<FormModal
  bind:open
  title={medication ? 'Edit medication' : 'Add medication'}
  width="34rem"
  canSubmit={!!draft.value.name.trim()}
  submitLabel={medication ? 'Save' : 'Add'}
  onSubmit={save}
  onCancel={() => (open = false)}
>
  <div class="vstack">
    <!-- A third of the width at the least, so the fields go two to a row and
         still two to a row on a phone. -->
    <FormGrid min="max(8rem, 34%)">
      <Field label="Name" required wide class="grid-full">
        <Input type="text" bind:value={draft.value.name} required placeholder="Lipitor" />
      </Field>
      <Field label="Generic name">
        <Input type="text" bind:value={draft.value.generic_name} />
      </Field>
      <Field label="Category">
        <Select
          value={draft.value.category}
          options={CATEGORY_OPTIONS}
          onValueChange={(v) => (draft.value.category = v as MedicationCategory)}
          ariaLabel="Category"
          fullWidth
        />
      </Field>
      <Field label="Dose">
        <Input type="text" bind:value={draft.value.dose} placeholder="20" />
      </Field>
      <Field label="Unit">
        <Input type="text" bind:value={draft.value.dose_unit} placeholder="mg" />
      </Field>
      <Field label="Frequency">
        <AutocompleteInput
          bind:value={draft.value.frequency}
          options={FREQUENCY_SUGGESTIONS}
          placeholder="Daily"
        />
      </Field>
      <Field label="Route">
        <Select
          value={draft.value.route}
          options={routeOptions}
          onValueChange={(v) => (draft.value.route = v)}
          ariaLabel="Route"
          fullWidth
        />
      </Field>
      {#if showPrescribing}
        <Field label="Prescriber">
          <Input type="text" bind:value={draft.value.prescriber} />
        </Field>
        <Field label="Pharmacy">
          <Input type="text" bind:value={draft.value.pharmacy} />
        </Field>
      {/if}
      <Field label="Reason" wide class="grid-full">
        <Input type="text" bind:value={draft.value.reason} />
      </Field>
      <Field label="Start date" class={medication ? undefined : 'grid-full'}>
        <Input type="date" bind:value={draft.value.start_date} />
      </Field>
      {#if medication}
        <Field label="End date" error={endDateError}>
          <Input
            type="date"
            bind:value={draft.value.end_date}
            invalid={!!endDateError}
            oninput={() => (endDateError = '')}
          />
        </Field>
      {/if}
    </FormGrid>
    {#if medication}
      <Checkbox label="Currently taking" bind:checked={draft.value.active} onchange={setActive} />
    {/if}
    <Field label="Notes" wide>
      <TextArea rows={3} bind:value={draft.value.notes} />
    </Field>
  </div>
</FormModal>
