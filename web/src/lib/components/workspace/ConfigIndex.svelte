<script lang="ts">
  import { BookOpen, FileText } from '@lucide/svelte';
  import IndexCaption from './IndexCaption.svelte';
  import IndexRow from './IndexRow.svelte';
  import { Badge, EmptyState, KebabMenu, type KebabItem, LoadState } from '@minot/ui';
  import type { WorkspaceConfigFile } from '$lib/api';
  import { formatBytes } from '$lib/format';
  import { configFileDescription, configFileLabel } from './configFiles';

  let {
    label,
    botName,
    caption,
    reachNote = null,
    empty,
    files,
    loading,
    error,
    onEdit,
    onRetry,
    revealAction,
  }: {
    label: string;
    botName: string;
    caption: string;
    /** The bot icon's sentence for the whole list, when every entry shares one reach. */
    reachNote?: string | null;
    empty: string;
    files: WorkspaceConfigFile[];
    loading: boolean;
    error: string;
    onEdit: (file: WorkspaceConfigFile) => void;
    onRetry: () => void;
    revealAction: (
      ref: string | null | undefined,
      provider?: 'workspace' | 'drive',
      available?: boolean,
    ) => KebabItem;
  } = $props();
</script>

<section class="index" aria-label={label}>
  <LoadState {loading} {error} {onRetry} empty={!files.length}>
    {#snippet emptyState()}
      <EmptyState>{empty}</EmptyState>
    {/snippet}
    <IndexCaption {caption} {reachNote} />
    <ul class="list-reset">
      {#each files as file (file.name)}
        {#snippet state()}
          {#if !file.editable}
            <Badge size="sm" variant="warn">Not a plain file</Badge>
          {:else}
            <Badge size="sm">Not created yet</Badge>
          {/if}
        {/snippet}
        <IndexRow
          icon={file.kind === 'skill' ? BookOpen : FileText}
          badges={file.editable && file.exists ? undefined : state}
        >
          {#snippet name()}
            <button
              type="button"
              class="index-name button-reset truncate"
              disabled={!file.editable}
              title={file.name}
              onclick={() => onEdit(file)}>{configFileLabel(file)}</button
            >
          {/snippet}
          <!-- Every skill's would say the same, and the caption above says it once. -->
          {#if file.kind !== 'skill'}
            <span class="caption">{configFileDescription(file, botName)}</span>
          {/if}
          {#snippet trailing()}
            {#if file.editable && file.exists && file.size !== null}
              <span class="caption">{formatBytes(file.size)}</span>
            {/if}
            <KebabMenu
              ariaLabel={`Actions for ${file.name}`}
              items={[
                { label: 'Edit', disabled: !file.editable, onSelect: () => onEdit(file) },
                revealAction(file.view_path, 'workspace', file.exists),
              ]}
            />
          {/snippet}
        </IndexRow>
      {/each}
    </ul>
  </LoadState>
</section>
