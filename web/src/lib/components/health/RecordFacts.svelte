<script lang="ts">
  import { Card } from '@minot/ui';

  interface Props {
    facts: { label: string; value: string | null | undefined }[];
    notes?: string | null;
    /** Where the record came from, under everything else. */
    source?: string;
  }

  let { facts, notes, source }: Props = $props();

  const known = $derived(facts.filter((f) => f.value));
</script>

<Card title="Details">
  {#if known.length > 0}
    <dl class="kv facts">
      {#each known as fact (fact.label)}
        <dt>{fact.label}</dt>
        <dd>{fact.value}</dd>
      {/each}
    </dl>
  {:else if !notes}
    <p class="muted">Only the date is on record.</p>
  {/if}
  {#if source}<p class="caption">{source}</p>{/if}
</Card>

{#if notes}
  <Card title="Notes">
    <p class="notes">{notes}</p>
  </Card>
{/if}

<style>
  .facts {
    --kv-gap: var(--space-6);
    row-gap: var(--space-2);
  }
  .notes {
    max-width: 75ch;
    font-size: var(--text-sm);
    white-space: pre-wrap;
    line-height: var(--leading-relaxed);
  }
</style>
