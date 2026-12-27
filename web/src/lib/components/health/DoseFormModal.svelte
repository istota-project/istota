<script lang="ts">
  import { Disclosure, Field, FormGrid, FormModal, Input, Select, TextArea } from '@minot/ui';
  import { createDraft } from '@minot/ui/ui/draft.svelte';
  import { localDateISO } from '@minot/ui/dateFormat';
  import {
    createImmunization,
    updateImmunization,
    type Immunization,
    type ImmunizationRef,
  } from '$lib/api';
  import { DOSE_FIELDS, DOSE_ROUTE_OPTIONS } from '$lib/health/immunizations';
  import { textFields, textForm } from '$lib/health/recordForm';

  interface Props {
    open: boolean;
    /** The dose being edited, or null to log one. */
    dose: Immunization | null;
    /** The vaccines to choose from; a dose being edited keeps its name as text. */
    refs?: ImmunizationRef[];
    /** The vaccine a new dose starts on. */
    vaccine?: string;
    onSaved: () => unknown;
  }

  let { open = $bindable(), dose, refs = [], vaccine = 'Influenza', onSaved }: Props = $props();

  const newDose = () => textForm({ name: vaccine, date_given: localDateISO() }, DOSE_FIELDS);
  const draft = createDraft(newDose());
  let moreOpen = $state(false);

  $effect.pre(() => {
    if (!open) return;
    draft.reset(dose ? textForm(dose, DOSE_FIELDS) : newDose());
    moreOpen = dose !== null;
  });

  async function save() {
    const { name, date_given } = draft.value;
    if (dose) {
      const patch = textFields(draft.changed());
      if (Object.keys(patch).length === 0) return;
      await updateImmunization(dose.id, patch as Partial<Immunization>);
    } else {
      const entered = Object.entries(textFields(draft.value)).filter(([, v]) => v !== null);
      await createImmunization({ ...Object.fromEntries(entered), name, date_given });
    }
    await onSaved();
  }
</script>

<FormModal
  bind:open
  title={dose ? 'Edit dose' : 'Log dose'}
  width="34rem"
  canSubmit={!!draft.value.name.trim() && !!draft.value.date_given}
  onSubmit={save}
  onCancel={() => (open = false)}
>
  <div class="vstack">
    <FormGrid min="max(8rem, 34%)">
      <Field label="Vaccine">
        {#if dose}
          <Input type="text" bind:value={draft.value.name} required />
        {:else}
          <Select
            value={draft.value.name}
            options={refs.map((r) => ({ value: r.name, label: r.display_name }))}
            onValueChange={(v) => (draft.value.name = v)}
            ariaLabel="Vaccine"
            fullWidth
          />
        {/if}
      </Field>
      <Field label="Date given">
        <Input type="date" bind:value={draft.value.date_given} required />
      </Field>
      <Field label="Product">
        <Input type="text" bind:value={draft.value.product_name} placeholder="Fluzone" />
      </Field>
      <Field label="Facility">
        <Input type="text" bind:value={draft.value.facility} placeholder="Corner Pharmacy" />
      </Field>
    </FormGrid>
    <Disclosure summary="More fields" bind:open={moreOpen}>
      <div class="vstack">
        <FormGrid min="max(8rem, 34%)">
          <Field label="Manufacturer">
            <Input type="text" bind:value={draft.value.manufacturer} />
          </Field>
          <Field label="Dose label">
            <Input type="text" bind:value={draft.value.dose_label} placeholder="Booster" />
          </Field>
          <Field label="Lot number">
            <Input type="text" bind:value={draft.value.lot_number} />
          </Field>
          <Field label="CVX code">
            <Input type="text" bind:value={draft.value.cvx_code} />
          </Field>
          <Field label="Route">
            <Select
              value={draft.value.route}
              options={DOSE_ROUTE_OPTIONS}
              onValueChange={(v) => (draft.value.route = v)}
              ariaLabel="Route"
              fullWidth
            />
          </Field>
          <Field label="Site">
            <Input type="text" bind:value={draft.value.site} placeholder="Left deltoid" />
          </Field>
          <Field label="Administered by" wide class="grid-full">
            <Input type="text" bind:value={draft.value.administered_by} />
          </Field>
        </FormGrid>
        <Field label="Notes" wide>
          <TextArea bind:value={draft.value.notes} rows={3} />
        </Field>
      </div>
    </Disclosure>
  </div>
</FormModal>
