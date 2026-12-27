<script lang="ts">
  import type { Snippet } from 'svelte';
  import { Alert, Button, Card, FileDropZone, PageHeader, Steps, type StepItem } from '@minot/ui';

  interface Props {
    title: string;
    back: { href: string; label: string };
    /** Under the zone: what to give it, and what is read from it. */
    about: string;
    file: File | null;
    /** The second step, once something was read. */
    reviewing: boolean;
    /** What is being read, in words; undefined when nothing is. */
    reading?: string;
    ready?: boolean;
    readLabel?: string;
    onread: () => unknown;
    onclear?: () => void;
    error?: string;
    warnings?: string[];
    /** Stands in for the drop zone (pasted text). */
    instead?: Snippet;
    /** Beside the read button: the other ways in. */
    choices?: Snippet;
    /** The review's cards. */
    children: Snippet;
    /** The buttons that end the review. */
    actions: Snippet;
  }

  let {
    title,
    back,
    about,
    file = $bindable(),
    reviewing,
    reading,
    ready = !!file,
    readLabel = 'Read file',
    onread,
    onclear,
    error = '',
    warnings = [],
    instead,
    choices,
    children,
    actions,
  }: Props = $props();

  const steps: StepItem[] = [
    { id: 'file', label: 'File' },
    { id: 'review', label: 'Review' },
  ];
</script>

{#snippet problems()}
  {#if error}<Alert appearance="inline" variant="danger" role="alert">{error}</Alert>{/if}
{/snippet}

{#snippet cautions()}
  {#if warnings.length > 0}
    <Alert appearance="inline" variant="warn">
      {#each warnings as warning (warning)}<p class="warning">{warning}</p>{/each}
    </Alert>
  {/if}
{/snippet}

<!-- The page of every health import: a file is read, then what came out of it is
     checked before it is saved. The words about the file go under the zone, so
     the zone is in the same place on each page. -->
<div class="vstack page">
  <PageHeader {title} {back} />
  <Steps {steps} current={reviewing ? 'review' : 'file'} ariaLabel="Import steps" />

  {#if reviewing}
    {@render cautions()}
    {@render children()}
    {@render problems()}
    <div class="form-actions">{@render actions()}</div>
  {:else}
    <Card title="Source">
      {#if instead}
        {@render instead()}
      {:else}
        <FileDropZone bind:file busy={reading} onClear={onclear} />
      {/if}
      <p class="description about">{about}</p>
      {@render cautions()}
      {@render problems()}
      {#snippet footer()}
        {#if choices}<div class="choices">{@render choices()}</div>{/if}
        <Button
          variant="primary"
          disabled={!ready || !!reading}
          loading={!!reading}
          loadingLabel="Reading…"
          onclick={onread}>{readLabel}</Button
        >
      {/snippet}
    </Card>
  {/if}
</div>

<style>
  .page {
    --vstack-gap: var(--space-4);
    --page-header-gap: 0;
  }
  .about,
  .warning {
    margin: 0;
  }
  .choices {
    margin-inline-end: auto;
  }
</style>
