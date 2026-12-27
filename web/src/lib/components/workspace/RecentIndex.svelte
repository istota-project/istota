<script lang="ts">
  import IndexCaption from './IndexCaption.svelte';
  import IndexRow from './IndexRow.svelte';
  import { chatFileUrl, type WorkspaceRecent } from '$lib/api';
  import { EmptyState, KebabMenu, LoadState, Timestamp, type KebabItem } from '@minot/ui';
  import { fileIcon } from './filePresentation';

  let {
    label,
    botName,
    reachNote = null,
    recent,
    loading,
    error,
    onOpen,
    onRetry,
    revealAction,
  }: {
    label: string;
    botName: string;
    /** The bot icon's sentence for the whole list. */
    reachNote?: string | null;
    recent: WorkspaceRecent | null;
    loading: boolean;
    error: string;
    onOpen: (path: string) => void;
    onRetry: () => void;
    revealAction: (ref: string) => KebabItem;
  } = $props();

  function split(path: string) {
    const at = path.lastIndexOf('/');
    return { name: path.slice(at + 1), folder: at < 0 ? '' : path.slice(0, at) };
  }
</script>

<section class="index" aria-label={label}>
  <LoadState {loading} {error} {onRetry}>
    {#if recent?.status === 'off'}
      <EmptyState>Recent files are turned off on this server.</EmptyState>
    {:else if recent}
      {#if recent.files.length}
        <IndexCaption
          caption={`What you and ${botName} changed last in My files. A change to a note's properties alone does not count.`}
          {reachNote}
        />
        {#if recent.status === 'indexing'}
          <p class="caption index-note" role="status">
            {botName} is still going through your files, so some may be missing.
          </p>
        {/if}
        <ul class="list-reset">
          {#each recent.files as file (file.path)}
            {@const { name, folder } = split(file.path)}
            {#snippet title()}
              <button
                type="button"
                class="index-name button-reset truncate"
                title={file.path}
                onclick={() => onOpen(file.view_path)}>{name}</button
              >
            {/snippet}
            <IndexRow icon={fileIcon(name)} name={title}>
              <span class="caption truncate" title={folder || undefined}
                >{folder ? folder.split('/').join(' / ') : 'My files'}</span
              >
              {#snippet trailing()}
                <Timestamp class="caption" value={file.changed} format="relative" />
                <KebabMenu
                  ariaLabel={`Actions for ${file.path}`}
                  items={[
                    { label: 'Open', onSelect: () => onOpen(file.view_path) },
                    { label: 'Download', href: chatFileUrl(file.view_path), download: name },
                    revealAction(file.view_path),
                  ]}
                />
              {/snippet}
            </IndexRow>
          {/each}
        </ul>
      {:else if recent.status === 'indexing'}
        <EmptyState>{botName} is going through your files. Look again in a minute.</EmptyState>
      {:else}
        <EmptyState>No files yet.</EmptyState>
      {/if}
    {/if}
  </LoadState>
</section>

<style>
  .index-note {
    margin: 0;
    padding: 0 var(--space-3) var(--space-3);
  }
</style>
