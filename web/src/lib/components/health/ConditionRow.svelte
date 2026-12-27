<script lang="ts">
  import { Paperclip } from '@lucide/svelte';
  import { Badge, Chip, Icon, KebabMenu, type KebabItem } from '@minot/ui';
  import { formatDate } from '@minot/ui/dateFormat';
  import type { Diagnosis } from '$lib/api';
  import { humanize } from '$lib/health/encounters';
  import { diagnosisStatusVariant, severityVariant } from '$lib/health/status';

  interface Props {
    condition: Diagnosis;
    menu: KebabItem[];
    /** Where the name links to, on a page that is not the conditions list itself. */
    href?: string;
    /** For a row that is not under a heading naming its status. */
    showStatus?: boolean;
    /** The visits it was seen at, as links. */
    encounters?: { label: string; href: string }[];
    /** Makes the document count a button. */
    onDocuments?: () => void;
  }

  let { condition, menu, href, showStatus = false, encounters = [], onDocuments }: Props = $props();

  const documentCount = $derived(condition.document_count ?? 0);
  const documentsTitle = $derived(
    `${documentCount} attached document${documentCount === 1 ? '' : 's'}`,
  );
  const dated = $derived(
    condition.status === 'resolved' && condition.date_resolved
      ? `Resolved ${formatDate(condition.date_resolved)}`
      : condition.date_diagnosed
        ? `Diagnosed ${formatDate(condition.date_diagnosed)}`
        : '',
  );
</script>

<li class="row">
  <div class="text">
    <div class="hstack wrap">
      <span class="title-card name">
        {#if href}<a class="link-quiet" {href}>{condition.name}</a>{:else}{condition.name}{/if}
      </span>
      {#if showStatus}
        <Badge size="sm" variant={diagnosisStatusVariant(condition.status)}
          >{humanize(condition.status)}</Badge
        >
      {/if}
      {#if condition.severity}
        <Badge size="sm" variant={severityVariant(condition.severity)}
          >{humanize(condition.severity)}</Badge
        >
      {/if}
      {#if condition.icd10}<span class="code-chip muted">{condition.icd10}</span>{/if}
      {#if onDocuments && documentCount}
        <Chip size="xs" onclick={onDocuments} title={documentsTitle} aria-label={documentsTitle}
          ><Icon icon={Paperclip} size="xs" /> {documentCount}</Chip
        >
      {/if}
    </div>
    {#if dated || encounters.length > 0}
      <p class="caption">
        {dated}{#if encounters.length > 0}{dated ? ' · ' : ''}Seen at
          {#each encounters as e, i (e.href)}{i > 0 ? ', ' : ''}<a href={e.href}>{e.label}</a
            >{/each}{/if}
      </p>
    {/if}
    {#if condition.notes}<p class="notes">{condition.notes}</p>{/if}
  </div>
  <KebabMenu items={menu} ariaLabel="Actions for {condition.name}" />
</li>

<style>
  /* flex-start: a long name wraps, and a centred kebab would float against it. */
  .row {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--space-3);
  }
  .text {
    min-width: 0;
  }
  .name {
    overflow-wrap: anywhere;
  }
  .notes {
    margin-top: var(--space-1);
    max-width: 75ch;
    font-size: var(--text-sm);
    white-space: pre-wrap;
    line-height: var(--leading-snug);
  }
</style>
