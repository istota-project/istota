<script lang="ts">
  /**
   * One requested entry, so its kind reads at a glance wherever a job's requests are
   * listed: a raised reach as a toned badge, a skill and a host each behind a quiet
   * kind marker, the host in the code face. The raw entry stays in the tooltip.
   */
  import { Badge } from '@minot/ui';
  import {
    ACCESS_REQUEST_VARIANT,
    ENTRY_LABELS,
    UNBOUNDED_SKILLS,
    credentialOf,
    entryKind,
    skillOf,
    type EntryLabels,
  } from '$lib/settings/jobState';

  let { entry, labels = ENTRY_LABELS }: { entry: string; labels?: EntryLabels } = $props();

  const kind = $derived(entryKind(entry));
  const skill = $derived(skillOf(entry));
</script>

{#if kind === 'access'}
  <span class="request-entry">
    <Badge size="sm" variant={ACCESS_REQUEST_VARIANT[entry]}
      >{labels[entry as 'open' | 'public' | 'mail']}</Badge
    >
  </span>
{:else if kind === 'skill' && skill !== null}
  <span class="request-entry" title={entry}>
    <Badge
      size="sm"
      tone="subtle"
      variant={UNBOUNDED_SKILLS.has(skill) ? 'warn' : 'neutral'}
      class="entry-kind">{labels.skill}</Badge
    >
    <span class="entry-skill">{skill}</span>
  </span>
{:else if kind === 'credential'}
  <span class="request-entry" title={entry}>
    <Badge size="sm" tone="subtle" variant="warn" class="entry-kind"
      >{labels.credential ?? 'Credential'}</Badge
    >
    <span class="entry-skill">{credentialOf(entry)}</span>
  </span>
{:else}
  <span class="request-entry">
    <Badge size="sm" tone="subtle" class="entry-kind">{labels.host}</Badge>
    <span class="entry-host mono">{entry}</span>
  </span>
{/if}

<style>
  .request-entry {
    display: inline-flex;
    align-items: baseline;
    gap: var(--space-2);
    min-width: 0;
    overflow-wrap: anywhere;
  }
  /* One width for both markers, so the names after them start in one column. */
  .request-entry :global(.entry-kind) {
    flex: none;
    min-width: 3.25rem;
    justify-content: center;
  }
  .entry-skill {
    font-weight: var(--weight-medium);
  }
  .entry-host {
    font-size: var(--text-sm);
  }
</style>
