<script lang="ts" module>
  export type ImportStep = 'file' | 'statement' | 'review' | 'done';
</script>

<script lang="ts">
  import { Check } from '@lucide/svelte';
  import { Icon } from '@minot/ui';

  /**
   * Where the Import page is in its flow: pick a file, check a converted
   * statement (only when the file needed converting), map new accounts and
   * preview, then the result. Display only; the page decides the step.
   */

  interface Props {
    current: ImportStep;
    /** Whether the file needed converting, so the statement step is shown. */
    converted: boolean;
  }

  let { current, converted }: Props = $props();

  const STEPS: { id: ImportStep; label: string }[] = [
    { id: 'file', label: 'Choose a file' },
    { id: 'statement', label: 'Check the statement' },
    { id: 'review', label: 'Map accounts and preview' },
    { id: 'done', label: 'Imported' },
  ];

  const shown = $derived(STEPS.filter((s) => converted || s.id !== 'statement'));
  const at = $derived(shown.findIndex((s) => s.id === current));
</script>

<ol class="list-reset steps" aria-label="Import steps">
  {#each shown as step, i (step.id)}
    <li
      class="step"
      class:done={i < at || current === 'done'}
      class:current={i === at && current !== 'done'}
      aria-current={i === at ? 'step' : undefined}
    >
      <span class="mark" aria-hidden="true">
        {#if i < at || current === 'done'}<Icon icon={Check} size="xs" stroke={3} />{:else}{i +
            1}{/if}
      </span>
      <span class="label">{step.label}</span>
    </li>
  {/each}
</ol>

<style>
  .steps {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2) var(--space-4);
  }

  .step {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    color: var(--text-dim);
    font-size: var(--text-sm);
  }

  .mark {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 1.375rem;
    height: 1.375rem;
    border: 1px solid var(--border-default);
    border-radius: var(--radius-round);
    font-size: var(--text-xs);
    font-weight: var(--weight-semibold);
  }

  .done .mark {
    color: var(--status-success-fg);
    border-color: var(--status-success-fg);
  }

  .current {
    color: var(--text-primary);
    font-weight: var(--weight-medium);
  }

  .current .mark {
    background: var(--accent);
    border-color: var(--accent);
    color: var(--on-accent-fg);
  }

  @media (max-width: 640px) {
    .step:not(.current) .label {
      display: none;
    }
  }
</style>
