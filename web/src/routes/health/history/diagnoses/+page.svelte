<script lang="ts">
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { onMount } from 'svelte';
  import { Plus } from '@lucide/svelte';
  import { base } from '$app/paths';
  import {
    createDiagnosis,
    deleteDiagnosis,
    listDiagnoses,
    listEncounters,
    updateDiagnosis,
    type Diagnosis,
    type Encounter,
  } from '$lib/api';
  import {
    Button,
    Card,
    ConfirmDialog,
    Disclosure,
    EmptyState,
    Field,
    FormGrid,
    FormModal,
    Input,
    LoadState,
    Modal,
    PageHeader,
    Select,
    TextArea,
    type KebabItem,
    type SelectOption,
  } from '@minot/ui';
  import {
    encounterOptionLabel,
    linkableEncounterOptions,
    resolveById,
  } from '$lib/health/conditions';
  import { encounterTypeLabel } from '$lib/health/encounters';
  import ConditionRow from '$lib/components/health/ConditionRow.svelte';
  import DocumentList from '$lib/components/health/DocumentList.svelte';
  import LinkPicker from '$lib/components/health/LinkPicker.svelte';
  import { formatDate, localDateISO } from '@minot/ui/dateFormat';
  import { notifyError } from '@minot/ui/stores/notices';

  const statusOptions: SelectOption[] = [
    { value: 'active', label: 'Active' },
    { value: 'chronic', label: 'Chronic' },
    { value: 'resolved', label: 'Resolved' },
  ];
  const severityOptions: SelectOption[] = [
    { value: '', label: '—' },
    { value: 'mild', label: 'Mild' },
    { value: 'moderate', label: 'Moderate' },
    { value: 'severe', label: 'Severe' },
  ];

  let loading = $state(true);
  let error = $state('');
  let diagnoses: Diagnosis[] = $state([]);
  // Conditions have no detail page, so their documents open in a modal.
  let documentsFor: Diagnosis | null = $state(null);
  let encounters: Encounter[] = $state([]);

  // Add / edit form. `editing` is the record being edited; null = adding.
  let formOpen = $state(false);
  let editing: Diagnosis | null = $state(null);
  let formName = $state('');
  let formStatus = $state<'active' | 'chronic' | 'resolved'>('active');
  let formIcd10 = $state('');
  let formDateDiagnosed = $state(localDateISO());
  let formDateResolved = $state('');
  // A condition is seen at several visits, so this is a set the form builds up
  // rather than a single value.
  let formEncounterIds = $state<number[]>([]);
  let formSeverity = $state<'' | 'mild' | 'moderate' | 'severe'>('');
  let formNotes = $state('');
  const deleteTarget = createConfirm<Diagnosis>();

  async function load() {
    error = '';
    try {
      const [allResp, encResp] = await Promise.all([
        listDiagnoses({ status: 'all', limit: 500 }),
        listEncounters({ limit: 100 }),
      ]);
      diagnoses = allResp.diagnoses;
      encounters = encResp.encounters;
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to load conditions';
    } finally {
      loading = false;
    }
  }

  const active = $derived(diagnoses.filter((d) => d.status === 'active'));
  const chronic = $derived(diagnoses.filter((d) => d.status === 'chronic'));
  const resolved = $derived(diagnoses.filter((d) => d.status === 'resolved'));

  const encounterLabelFor = (e: Encounter) =>
    encounterOptionLabel(e, formatDate, encounterTypeLabel);

  const encounterOptions: SelectOption[] = $derived(
    linkableEncounterOptions(encounters, formEncounterIds, encounterLabelFor),
  );

  const stagedEncounters = $derived(resolveById(encounters, formEncounterIds));

  function resetForm() {
    editing = null;
    formName = '';
    formStatus = 'active';
    formIcd10 = '';
    formDateDiagnosed = localDateISO();
    formDateResolved = '';
    formEncounterIds = [];
    formSeverity = '';
    formNotes = '';
  }

  function startAdd() {
    resetForm();
    formOpen = true;
  }

  function startEdit(d: Diagnosis) {
    editing = d;
    formName = d.name;
    formStatus = d.status;
    formIcd10 = d.icd10 ?? '';
    formDateDiagnosed = d.date_diagnosed ?? '';
    formDateResolved = d.date_resolved ?? '';
    formEncounterIds = [...d.encounter_ids];
    formSeverity = d.severity ?? '';
    formNotes = d.notes ?? '';
    formOpen = true;
  }

  async function submit() {
    if (editing) {
      // Send explicit nulls rather than dropping the key: the API clears a
      // field only when it is present and null, so an emptied ICD-10 has to
      // be sent to actually take. `encounter_ids` is likewise a full
      // replacement, so an emptied list clears the links.
      await updateDiagnosis(editing.id, {
        name: formName,
        status: formStatus,
        icd10: formIcd10 || null,
        date_diagnosed: formDateDiagnosed || null,
        date_resolved: formStatus === 'resolved' ? formDateResolved || null : null,
        encounter_ids: formEncounterIds,
        severity: formSeverity || null,
        notes: formNotes || null,
      });
    } else {
      await createDiagnosis({
        name: formName,
        status: formStatus,
        icd10: formIcd10 || undefined,
        date_diagnosed: formDateDiagnosed || undefined,
        date_resolved: formDateResolved || undefined,
        encounter_ids: formEncounterIds,
        severity: formSeverity || undefined,
        notes: formNotes || undefined,
      });
    }
    await load();
  }

  // The status-transition action differs per section (active → resolve,
  // resolved → reactivate, chronic → neither); Delete is common to all three.
  function diagnosisMenu(d: Diagnosis, transition: 'resolve' | 'reactivate' | null): KebabItem[] {
    const items: KebabItem[] = [{ label: 'Edit', onSelect: () => startEdit(d) }];
    if (transition === 'resolve') {
      items.push({ label: 'Resolve', onSelect: () => void resolveOne(d) });
    } else if (transition === 'reactivate') {
      items.push({ label: 'Reactivate', onSelect: () => void reactivate(d) });
    }
    items.push({ label: 'Documents', onSelect: () => (documentsFor = d) });
    items.push({ label: 'Delete', danger: true, onSelect: () => deleteTarget.ask(d) });
    return items;
  }

  async function resolveOne(d: Diagnosis) {
    try {
      await updateDiagnosis(d.id, {
        status: 'resolved',
        date_resolved: localDateISO(),
      });
      await load();
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to resolve');
    }
  }

  async function reactivate(d: Diagnosis) {
    try {
      await updateDiagnosis(d.id, { status: 'active', date_resolved: null });
      await load();
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to reactivate');
    }
  }

  async function confirmDeletion() {
    if (!deleteTarget.target) return;
    await deleteDiagnosis(deleteTarget.target.id);
    await load();
  }

  function encounterLinks(d: Diagnosis): { label: string; href: string }[] {
    return d.encounter_ids.map((id) => {
      const e = encounters.find((x) => x.id === id);
      return {
        label: e
          ? `${encounterTypeLabel(e.encounter_type)} ${formatDate(e.encounter_date)}`
          : `encounter #${id}`,
        href: `${base}/health/history/encounter?id=${id}`,
      };
    });
  }

  onMount(load);
</script>

{#snippet headerActions()}
  <Button icon={Plus} onclick={startAdd}>Add condition</Button>
{/snippet}

{#snippet conditions(list: Diagnosis[], transition: 'resolve' | 'reactivate' | null)}
  <ul class="divided-list">
    {#each list as d (d.id)}
      <ConditionRow
        condition={d}
        menu={diagnosisMenu(d, transition)}
        encounters={encounterLinks(d)}
        onDocuments={() => (documentsFor = d)}
      />
    {/each}
  </ul>
{/snippet}

<LoadState {loading} {error} hasData={diagnoses.length > 0} onRetry={load}>
  {#snippet header()}
    <PageHeader
      title="Conditions"
      back={{ href: `${base}/health/history`, label: 'Medical history' }}
      actions={headerActions}
    />
  {/snippet}
  {#if diagnoses.length === 0}
    <EmptyState actionLabel="Add condition" onaction={startAdd}>No conditions on file.</EmptyState>
  {:else}
    <div class="vstack sections">
      <Card title="Active{active.length ? ` (${active.length})` : ''}">
        {#if active.length === 0}
          <EmptyState size="sm">No active conditions on file.</EmptyState>
        {:else}
          {@render conditions(active, 'resolve')}
        {/if}
      </Card>
      {#if chronic.length > 0}
        <Card title="Chronic ({chronic.length})">
          {@render conditions(chronic, null)}
        </Card>
      {/if}
      {#if resolved.length > 0}
        <Disclosure variant="card" summary="Resolved ({resolved.length})">
          {@render conditions(resolved, 'reactivate')}
        </Disclosure>
      {/if}
    </div>
  {/if}
</LoadState>

<FormModal
  bind:open={formOpen}
  title={editing ? 'Edit condition' : 'Add condition'}
  width="34rem"
  canSubmit={!!formName.trim()}
  onSubmit={submit}
  onCancel={() => (formOpen = false)}
>
  <div class="vstack">
    <FormGrid min="max(8rem, 34%)">
      <Field label="Name" required wide class="grid-full">
        <Input type="text" bind:value={formName} required placeholder="Hypertension" />
      </Field>
      <Field label="Status">
        <Select
          value={formStatus}
          options={statusOptions}
          onValueChange={(v) => (formStatus = v as 'active' | 'chronic' | 'resolved')}
          ariaLabel="Status"
          fullWidth
        />
      </Field>
      <Field label="Severity">
        <Select
          value={formSeverity}
          options={severityOptions}
          onValueChange={(v) => (formSeverity = v as '' | 'mild' | 'moderate' | 'severe')}
          ariaLabel="Severity"
          fullWidth
        />
      </Field>
      <Field label="ICD-10">
        <Input type="text" bind:value={formIcd10} placeholder="K64.0" />
      </Field>
      <Field label="Date diagnosed">
        <Input type="date" bind:value={formDateDiagnosed} />
      </Field>
      {#if formStatus === 'resolved'}
        <Field label="Date resolved">
          <Input type="date" bind:value={formDateResolved} />
        </Field>
      {/if}
    </FormGrid>
    <LinkPicker
      label="Linked encounters"
      picked={stagedEncounters.map((e) => ({ id: e.id, label: encounterLabelFor(e) }))}
      options={encounterOptions}
      placeholder="Link an encounter…"
      empty="No encounters to link"
      onAdd={(id) => (formEncounterIds = [...formEncounterIds, id])}
      onRemove={(id) => (formEncounterIds = formEncounterIds.filter((x) => x !== id))}
    />
    <Field label="Notes" wide>
      <TextArea bind:value={formNotes} rows={3} />
    </Field>
  </div>
</FormModal>

{#if documentsFor}
  <Modal
    open={true}
    title="Documents — {documentsFor.name}"
    width="42rem"
    onOpenChange={(open) => {
      if (!open) {
        documentsFor = null;
        // The paperclip counts come from the list endpoint, so a change made
        // in here has to be reflected on the cards behind it.
        void load();
      }
    }}
  >
    <DocumentList entityType="diagnosis" entityId={documentsFor.id} autoload />
  </Modal>
{/if}

{#if deleteTarget.target}
  <ConfirmDialog
    bind:open={deleteTarget.open}
    title="Delete condition"
    busyLabel="Deleting…"
    confirmLabel="Delete"
    onConfirm={confirmDeletion}
  >
    {#snippet body()}
      <p>
        Are you sure you want to delete <strong>{deleteTarget.target?.name}</strong>? Permanently
        removes it from your history. This cannot be undone.
      </p>
    {/snippet}
  </ConfirmDialog>
{/if}

<style>
  .sections {
    --vstack-gap: var(--space-4);
  }
</style>
