<script lang="ts">
  import { Plus, Trash2 } from '@lucide/svelte';
  import { Button, Checkbox, EmptyState, Icon, IconButton, Menu, type MenuItem } from '@minot/ui';
  import type { ComponentProps } from 'svelte';
  import type { BriefingSourceDraft } from '$lib/api';
  import SourceConfigFields from './SourceConfigFields.svelte';
  import { sourceKindLabel } from './settings/briefingSettings';
  import { sourceIcon } from './sourceIcons';

  /**
   * The sources of one block, each with its own settings, in the personal,
   * group and shared block editors alike. What `SourceConfigFields` offers to
   * pick from passes straight through.
   */
  type Props = Omit<ComponentProps<typeof SourceConfigFields>, 'kind' | 'config' | 'onChange'> & {
    sources: BriefingSourceDraft[];
    kinds: string[];
    /** Kinds listed but not addable now, such as feeds with none subscribed. */
    unavailableKinds?: string[];
    /** Offer to switch a source off. One already off keeps its switch. */
    allowDisable?: boolean;
    empty?: string;
  };
  let {
    sources = $bindable(),
    kinds,
    unavailableKinds = [],
    allowDisable = false,
    empty = 'No sources yet. Add one to fill this block.',
    ...choices
  }: Props = $props();

  function add(kind: string) {
    const config = kind.startsWith('personal_') ? { owner_id: choices.userId ?? '' } : {};
    sources = [...sources, { kind, config, enabled: true }];
  }

  function patch(index: number, change: Record<string, unknown>) {
    const config = { ...sources[index].config, ...change };
    for (const [key, value] of Object.entries(change)) {
      if (value === undefined || value === null) delete config[key];
    }
    sources[index] = { ...sources[index], config };
  }

  const items = $derived<MenuItem[]>(
    kinds.map((kind) => ({
      label: sourceKindLabel(kind),
      icon: sourceIcon(kind),
      disabled: unavailableKinds.includes(kind),
      onSelect: () => add(kind),
    })),
  );
</script>

<section aria-label="Block sources" class="sources">
  <div class="sources-head">
    <h3 class="title-card">Sources</h3>
    <Menu {items} label="Add source">
      {#snippet trigger(props)}
        <Button {...props} variant="secondary" size="sm" icon={Plus}>Add source</Button>
      {/snippet}
    </Menu>
  </div>
  {#if sources.length === 0}
    <EmptyState size="sm">{empty}</EmptyState>
  {/if}
  {#each sources as source, index}
    <div class="source" class:off={source.enabled === false}>
      <div class="source-head">
        <span class="source-kind title-card">
          <span class="source-icon"><Icon icon={sourceIcon(source.kind)} size="sm" /></span>
          {sourceKindLabel(source.kind)}
        </span>
        {#if allowDisable || source.enabled === false}
          <Checkbox
            label="Enabled"
            tone="muted"
            checked={source.enabled !== false}
            onchange={(on) => (sources[index] = { ...source, enabled: on })}
          />
        {/if}
        <IconButton
          size="sm"
          danger
          label={`Remove source ${index + 1}`}
          title="Remove source"
          onclick={() => (sources = sources.filter((_, i) => i !== index))}
          icon={Trash2}
        />
      </div>
      <div class="source-body">
        <SourceConfigFields
          {...choices}
          kind={source.kind}
          config={source.config ?? {}}
          onChange={(change) => patch(index, change)}
        />
      </div>
    </div>
  {/each}
</section>

<style>
  .sources {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    min-width: 0;
  }
  .sources-head,
  .source-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-3);
  }
  .source {
    border: 1px solid var(--border-default);
    border-radius: var(--radius-card);
    min-width: 0;
    overflow: hidden;
  }
  /* The band a card's title has, a step down: this is one entry of a form. */
  .source-head {
    padding: var(--space-1) var(--space-2) var(--space-1) var(--space-3);
    background: var(--card-head-bg);
  }
  .source-kind {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    flex: 1;
    min-width: 0;
  }
  .source-icon {
    display: inline-flex;
    color: var(--accent-amber);
  }
  .source-body {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    padding: var(--space-3);
    border-top: 1px solid var(--border-subtle);
  }
  .off .source-kind,
  .off .source-body {
    opacity: 0.6;
  }
</style>
