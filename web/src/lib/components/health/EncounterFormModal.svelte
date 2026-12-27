<script lang="ts">
  import { Field, FormGrid, FormModal, Input, Select, TextArea } from '@minot/ui';
  import { createDraft } from '@minot/ui/ui/draft.svelte';
  import { localDateISO } from '@minot/ui/dateFormat';
  import { notifyWarning } from '@minot/ui/stores/notices';
  import {
    createEncounter,
    linkDiagnosisEncounter,
    updateEncounter,
    type Diagnosis,
    type Encounter,
  } from '$lib/api';
  import {
    conditionOptionLabel,
    linkableConditionOptions,
    resolveById,
  } from '$lib/health/conditions';
  import { ENCOUNTER_FIELDS, encounterTypeOptions } from '$lib/health/encounters';
  import { textFields, textForm } from '$lib/health/recordForm';
  import LinkPicker from './LinkPicker.svelte';

  interface Props {
    open: boolean;
    /** The encounter being edited, or null to add one. */
    encounter: Encounter | null;
    /** Conditions a new encounter can be linked to; the page of one already saved links its own. */
    conditions?: Diagnosis[];
    onSaved: () => unknown;
  }

  let { open = $bindable(), encounter, conditions = [], onSaved }: Props = $props();

  const newEncounter = () =>
    textForm({ encounter_date: localDateISO(), encounter_type: 'visit' }, ENCOUNTER_FIELDS);
  const draft = createDraft(newEncounter());
  // Held until the encounter exists, and then linked one PUT each.
  let conditionIds: number[] = $state([]);
  const staged = $derived(resolveById(conditions, conditionIds));

  $effect.pre(() => {
    if (!open) return;
    draft.reset(encounter ? textForm(encounter, ENCOUNTER_FIELDS) : newEncounter());
    conditionIds = [];
  });

  async function add() {
    const entered = Object.entries(textFields(draft.value)).filter(([, v]) => v !== null);
    const { encounter_date, encounter_type } = draft.value;
    const { id } = await createEncounter({
      ...Object.fromEntries(entered),
      encounter_date,
      encounter_type,
    });

    // There is no server-side "create with diagnoses" call, so linking is one
    // request per condition after the fact. The encounter is already saved by
    // this point, so a link failure must not be reported as a failed save: it
    // is named separately and the form still closes.
    const failed: string[] = [];
    await Promise.all(
      staged.map(async (d) => {
        try {
          await linkDiagnosisEncounter(d.id, id);
        } catch {
          failed.push(d.name);
        }
      }),
    );
    if (failed.length) {
      notifyWarning(
        `Encounter saved, but could not link ${failed.join(', ')}. Link from the encounter page.`,
      );
    }
  }

  async function save() {
    if (encounter) {
      const patch = textFields(draft.changed());
      if (Object.keys(patch).length === 0) return;
      await updateEncounter(encounter.id, patch as Partial<Encounter>);
    } else {
      await add();
    }
    await onSaved();
  }
</script>

<FormModal
  bind:open
  title={encounter ? 'Edit encounter' : 'Add encounter'}
  width="34rem"
  canSubmit={!!draft.value.encounter_date}
  onSubmit={save}
  onCancel={() => (open = false)}
>
  <div class="vstack">
    <FormGrid min="max(8rem, 34%)">
      <Field label="Date">
        <Input type="date" bind:value={draft.value.encounter_date} required />
      </Field>
      <Field label="Type">
        <!-- A type already stored stays selectable, so opening the form never
             switches a free-text one to the first option. -->
        <Select
          value={draft.value.encounter_type}
          options={encounterTypeOptions([draft.value.encounter_type])}
          onValueChange={(v) => (draft.value.encounter_type = v)}
          ariaLabel="Type"
          fullWidth
        />
      </Field>
      <Field label="Provider">
        <Input type="text" bind:value={draft.value.provider} placeholder="Dr. Smith" />
      </Field>
      <Field label="Facility">
        <Input type="text" bind:value={draft.value.facility} placeholder="Riverside Clinic" />
      </Field>
      <Field label="Specialty" wide class="grid-full">
        <Input type="text" bind:value={draft.value.specialty} placeholder="Cardiology" />
      </Field>
      <Field label="Reason" wide class="grid-full">
        <Input type="text" bind:value={draft.value.reason} placeholder="Annual physical" />
      </Field>
    </FormGrid>
    <Field label="Notes" wide>
      <TextArea bind:value={draft.value.notes} rows={3} />
    </Field>
    {#if !encounter && conditions.length > 0}
      <LinkPicker
        label="Conditions"
        picked={staged.map((d) => ({ id: d.id, label: conditionOptionLabel(d) }))}
        options={linkableConditionOptions(conditions, conditionIds)}
        placeholder="Link an existing condition…"
        empty="No conditions to link"
        onAdd={(id) => (conditionIds = [...conditionIds, id])}
        onRemove={(id) => (conditionIds = conditionIds.filter((x) => x !== id))}
      />
    {/if}
  </div>
</FormModal>
