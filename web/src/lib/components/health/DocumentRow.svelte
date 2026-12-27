<script lang="ts">
  import { KebabMenu, type KebabItem } from '@minot/ui';
  import type { DocumentEntity, HealthDocument } from '$lib/api';
  import { documentName, openDocumentImage, formatBytes, mimeLabel } from '$lib/health/documents';
  import { formatDate } from '@minot/ui/dateFormat';

  interface Props {
    doc: HealthDocument;
    /** The record this row is being shown under, if any. */
    entityType?: DocumentEntity;
    entityId?: number;
    /** Omitted on a read-only surface (no detach target). */
    onDetach?: (doc: HealthDocument) => void;
    onDelete?: (doc: HealthDocument) => void;
  }

  let { doc, entityType, entityId, onDetach, onDelete }: Props = $props();

  const name = $derived(documentName(doc));

  const details = $derived(
    [mimeLabel(doc.mime), formatBytes(doc.byte_size), formatDate(doc.created_at)]
      .filter(Boolean)
      .join(' · '),
  );

  const menu = $derived.by(() => {
    const items: KebabItem[] = [
      { label: 'Open', href: doc.url, onClick: (event) => openDocumentImage(event, doc) },
    ];
    if (onDetach && entityType && entityId) {
      items.push({ label: 'Detach', onSelect: () => onDetach(doc) });
    }
    if (onDelete) {
      items.push({ label: 'Delete', danger: true, onSelect: () => onDelete(doc) });
    }
    return items;
  });
</script>

<li class="row">
  <div class="text">
    <a
      class="link-quiet title-card name"
      href={doc.url}
      onclick={(event) => openDocumentImage(event, doc)}
      title={name}>{name}</a
    >
    <p class="caption">{details}</p>
    {#if doc.notes}<p class="caption">{doc.notes}</p>{/if}
  </div>
  <KebabMenu items={menu} ariaLabel="Document actions" />
</li>

<style>
  /* flex-start: a long document name wraps, and a centred row would float
     the kebab against the middle of it. */
  .row {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--space-3);
  }
  .text {
    min-width: 0;
  }
  /* A long scanner-generated filename must not widen its column. */
  .name {
    overflow-wrap: anywhere;
  }
</style>
