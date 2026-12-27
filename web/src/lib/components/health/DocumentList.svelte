<script lang="ts">
  import { onMount } from 'svelte';
  import { Alert, ConfirmDialog, FileDropZone } from '@minot/ui';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import {
    deleteDocument,
    getDocument,
    listDocuments,
    unlinkDocument,
    uploadDocument,
    type DocumentEntity,
    type HealthDocument,
  } from '$lib/api';
  import { documentName, otherRecordsWarning } from '$lib/health/documents';
  import DocumentRow from './DocumentRow.svelte';

  interface Props {
    entityType: DocumentEntity;
    entityId: number;
    /** Server-supplied initial list. The component owns it after mount. */
    documents?: HealthDocument[];
    /**
     * Fetch the list on mount instead of trusting `documents`. For a surface
     * whose parent payload doesn't carry them — the conditions modal, which
     * opens off a list row rather than a detail response.
     */
    autoload?: boolean;
    /** Called after any change, so a parent list can refresh its counts. */
    onChanged?: () => void;
  }

  let { entityType, entityId, documents = [], autoload = false, onChanged }: Props = $props();

  // The parent's `documents` is the source of truth until this component
  // changes something; `fetched` then takes over. Modelling it that way (an
  // override rather than a copy) means a parent reload can't be silently
  // ignored, and the entity-change reset is one line.
  let fetched = $state<HealthDocument[] | null>(null);
  let error = $state('');
  let uploading = $state(false);

  const entity = $derived({ type: entityType, id: entityId });
  const entityKey = $derived(`${entityType}:${entityId}`);
  const docs = $derived(fetched ?? documents);

  $effect(() => {
    entityKey; // Track: a different record means our override is stale.
    fetched = null;
  });

  onMount(() => {
    if (autoload) void refresh();
  });

  // What the confirm dialog asks, and the action it runs. A failure rejects
  // into the dialog, which stays open to say so.
  const pending = createConfirm<{
    title: string;
    message: string;
    label: string;
    busyLabel: string;
    run: () => Promise<void>;
  }>();

  async function refresh() {
    try {
      const out = await listDocuments(entity);
      fetched = out.documents;
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to load documents';
    }
    onChanged?.();
  }

  async function upload(files: File[]) {
    error = '';
    uploading = true;
    try {
      for (const file of files) {
        await uploadDocument(file, entity);
      }
      await refresh();
    } catch (e) {
      error = e instanceof Error ? e.message : 'Upload failed';
    } finally {
      uploading = false;
    }
  }

  function askDetach(doc: HealthDocument) {
    pending.ask({
      title: 'Detach document',
      message:
        `Are you sure you want to detach "${documentName(doc)}" from this record? ` +
        'The document itself is kept and stays attached to any other record.',
      label: 'Detach',
      busyLabel: 'Detaching…',
      run: async () => {
        await unlinkDocument(doc.id, entity);
        await refresh();
      },
    });
  }

  async function askDelete(doc: HealthDocument) {
    // The consequence depends on what else points at it, so read the links
    // before wording the warning rather than guessing.
    let otherLinks = 0;
    try {
      const detail = await getDocument(doc.id);
      otherLinks = detail.links.filter(
        (l) => !(l.entity_type === entityType && l.entity_id === entityId),
      ).length;
    } catch {
      otherLinks = 0;
    }
    const extra = otherRecordsWarning(otherLinks);
    pending.ask({
      title: 'Delete document',
      message:
        `Are you sure you want to delete "${documentName(doc)}"? ` +
        `This cannot be undone.${extra ? ` ${extra}` : ''}`,
      label: 'Delete',
      busyLabel: 'Deleting…',
      run: async () => {
        await deleteDocument(doc.id);
        await refresh();
      },
    });
  }
</script>

<div class="vstack">
  {#if docs.length > 0}
    <ul class="divided-list">
      {#each docs as doc (doc.id)}
        <DocumentRow {doc} {entityType} {entityId} onDetach={askDetach} onDelete={askDelete} />
      {/each}
    </ul>
  {/if}
  {#if error}<Alert appearance="inline" variant="danger" role="alert">{error}</Alert>{/if}
  <FileDropZone
    multiple
    accept="image/*,application/pdf,text/plain"
    types="PDF, image or text"
    busy={uploading ? 'Uploading…' : undefined}
    onFiles={upload}
  />
</div>

{#if pending.target}
  {@const action = pending.target}
  <ConfirmDialog
    bind:open={pending.open}
    title={action.title}
    message={action.message}
    confirmLabel={action.label}
    busyLabel={action.busyLabel}
    confirmVariant="danger"
    onConfirm={action.run}
  />
{/if}
