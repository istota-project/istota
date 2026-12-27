<script lang="ts">
  import { FileCode, FileText } from '@lucide/svelte';
  import IndexCaption from './IndexCaption.svelte';
  import IndexRow from './IndexRow.svelte';
  import type { WorkspaceScriptRef, WorkspaceScriptsIndex } from '$lib/api';
  import { EmptyState, KebabMenu, LoadState, Alert, type KebabItem, Timestamp } from '@minot/ui';
  import { brokenKind, scriptRefSource, scriptRefState, type ScriptKind } from './scriptFiles';

  let {
    label,
    caption,
    reachNote = null,
    empty,
    kind,
    index,
    loading,
    error,
    onOpen,
    onRetry,
    revealAction,
  }: {
    label: string;
    caption: string;
    /** The bot icon's sentence for the whole list, when every entry shares one reach. */
    reachNote?: string | null;
    empty: string;
    kind: ScriptKind;
    index: WorkspaceScriptsIndex | null;
    loading: boolean;
    error: string;
    onOpen: (path: string) => void;
    onRetry: () => void;
    revealAction: (ref: string) => KebabItem;
  } = $props();

  let files = $derived(index?.files.filter((file) => file.kind === kind) ?? []);
  let broken = $derived(index?.broken.filter((item) => brokenKind(item) === kind) ?? []);
  let notes = $derived.by(() => {
    if (!index) return [];
    const out: string[] = [];
    if (index.truncated)
      out.push('Some files are not shown because the listing reached its limit.');
    if (index.sources.cron === 'error')
      out.push('CRON.md could not be read; references from it are not shown.');
    if (index.sources.heartbeat === 'error')
      out.push('HEARTBEAT.md could not be read; references from it are not shown.');
    if (index.sources.scripts === 'refused')
      out.push('The scripts folder could not be read safely.');
    return out;
  });
</script>

{#snippet jobs(refs: WorkspaceScriptRef[])}
  {#each refs as ref, i}{i ? ', ' : ''}{scriptRefSource(ref)}:
    <span class="job">{ref.name}</span>{scriptRefState(ref)
      ? ` (${scriptRefState(ref)})`
      : ''}{/each}
{/snippet}

<section class="index" aria-label={label}>
  <LoadState {loading} {error} {onRetry}>
    {#if index}
      {#if broken.length}
        <div class="broken">
          <Alert title="Jobs refer to missing files" collapsed={false}>
            <ul class="list-reset">
              {#each broken as item (item.path)}
                <li>
                  <strong>{item.path}</strong>, used by {@render jobs(item.referenced_by)}
                </li>
              {/each}
            </ul>
          </Alert>
        </div>
      {/if}
      {#if files.length}
        <IndexCaption {caption} {reachNote} />
        <ul class="list-reset">
          {#each files as file (file.path)}
            {@const viewPath = `${index.scripts_view_path}/${file.path}`}
            <IndexRow icon={kind === 'script' ? FileCode : FileText}>
              {#snippet name()}
                <button
                  type="button"
                  class="index-name button-reset truncate"
                  title={file.path}
                  onclick={() => onOpen(viewPath)}>{file.path}</button
                >
              {/snippet}
              <span class="caption" class:lead={file.description}
                >{file.description || 'No description'}</span
              >
              <span class="caption">
                {#if file.referenced_by.length}Used by {@render jobs(file.referenced_by)}{:else}Not
                  used by any job{/if}{#if file.mentioned_in.length}{' '}· mentioned in {file
                    .mentioned_in.length}
                  {file.mentioned_in.length === 1 ? 'prompt' : 'prompts'}{/if}
              </span>
              {#snippet trailing()}
                <Timestamp class="caption" value={file.modified} />
                <KebabMenu
                  ariaLabel={`Actions for ${file.path}`}
                  items={[
                    { label: 'Open', onSelect: () => onOpen(viewPath) },
                    revealAction(viewPath),
                  ]}
                />
              {/snippet}
            </IndexRow>
          {/each}
        </ul>
      {:else}
        <EmptyState>{empty}</EmptyState>
      {/if}
      {#each notes as note}
        <p class="caption index-note" role="status">{note}</p>
      {/each}
    {/if}
  </LoadState>
</section>

<style>
  .broken {
    padding: var(--space-3) var(--space-3) 0;
  }
  .broken ul {
    padding-left: var(--space-4);
    list-style: disc;
  }
  .index-note {
    margin: 0;
    padding: var(--space-3);
  }
  /* The job's own name, apart from the words around it. */
  .job {
    color: var(--text-secondary);
  }
</style>
