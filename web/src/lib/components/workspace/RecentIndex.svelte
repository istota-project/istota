<script lang="ts">
  import FirstLine from './FirstLine.svelte';
  import IndexCaption from './IndexCaption.svelte';
  import { chatFileUrl, type WorkspaceRecent } from '$lib/api';
  import { EmptyState, Icon, KebabMenu, LoadState, Timestamp, type KebabItem } from '@minot/ui';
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
            <li class="record-row record-row--divided index-row">
              <FirstLine accent><Icon icon={fileIcon(name)} size="sm" /></FirstLine>
              <div class="index-text">
                <button
                  type="button"
                  class="index-name button-reset truncate"
                  title={file.path}
                  onclick={() => onOpen(file.view_path)}>{name}</button
                >
                <span class="caption truncate" title={folder || undefined}
                  >{folder ? folder.split('/').join(' / ') : 'My files'}</span
                >
              </div>
              <FirstLine>
                <Timestamp class="caption index-detail" value={file.changed} format="relative" />
                <KebabMenu
                  ariaLabel={`Actions for ${file.path}`}
                  items={[
                    { label: 'Open', onSelect: () => onOpen(file.view_path) },
                    { label: 'Download', href: chatFileUrl(file.view_path), download: name },
                    revealAction(file.view_path),
                  ]}
                />
              </FirstLine>
            </li>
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
  /* A record row (table.css), ruled like the file table beside it. */
  .index-row {
    align-items: center;
  }
  .index-text {
    display: flex;
    flex-direction: column;
    flex: 1;
    min-width: 0;
  }
  .index-name {
    align-self: flex-start;
    max-width: 100%;
    color: var(--text-primary);
    text-align: left;
  }
  .index-name:hover {
    text-decoration: underline;
  }
  .index-row :global(.index-detail) {
    white-space: nowrap;
  }
</style>
