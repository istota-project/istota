<script lang="ts">
  import { onMount } from 'svelte';
  import {
    getBriefingTargets,
    getGroupBriefings,
    getGroupBriefingPreferences,
    getGroupDeliveryPreferences,
    saveGroupBriefingPreferences,
    saveGroupDeliveryPreferences,
    type BriefingDeliveryPreferences,
    type BriefingTarget,
    type GroupBriefingDefinition,
  } from '$lib/api';
  import { Newspaper, Users } from '@lucide/svelte';
  import { Card, Checkbox, DataTable, EmptyState, Icon, type DataTableColumn } from '@minot/ui';
  import { useHeaderSave } from '@minot/ui/stores/headerSave';
  import { notifyError } from '@minot/ui/stores/notices';
  import { trackChanges } from '@minot/ui/ui/draft.svelte';
  import { channelLabel, derivedTitle } from './settings/briefingSettings';

  // A member's own choices about group briefings: one row per group for every
  // briefing in it, including later ones, then one per briefing. A mute at
  // either level wins, so a briefing row is locked while its group row is on.
  type Row = {
    definition: GroupBriefingDefinition;
    prefs: BriefingDeliveryPreferences;
  };
  type Entry = { target: BriefingTarget; group: BriefingDeliveryPreferences; rows: Row[] };
  type Choices = [BriefingDeliveryPreferences, BriefingDeliveryPreferences[]];
  let entries = $state<Entry[]>([]);
  let loaded = $state(false);
  let saving = $state(false);
  let failed = $state(false);

  // Only the choices are compared; the group and briefing records beside them
  // are what the page shows, not what it saves.
  const changes = trackChanges(() =>
    entries.map((e): Choices => [e.group, e.rows.map((r) => r.prefs)]),
  );
  const pick = (p: BriefingDeliveryPreferences) => ({
    outbound_muted: p.outbound_muted,
    in_app_muted: p.in_app_muted,
  });

  onMount(async () => {
    try {
      const { targets } = await getBriefingTargets();
      const groups = targets.filter((t) => t.scope === 'group' && t.capabilities.receive_briefings);
      entries = await Promise.all(
        groups.map(async (target) => {
          const id = target.group_id!;
          const [group, list] = await Promise.all([
            getGroupDeliveryPreferences(id),
            getGroupBriefings(id),
          ]);
          const rows = await Promise.all(
            list.items.map(async (definition) => ({
              definition,
              prefs: pick(await getGroupBriefingPreferences(id, definition.name)),
            })),
          );
          return { target, group: pick(group), rows };
        }),
      );
      changes.mark();
    } catch {
      failed = true;
    } finally {
      loaded = true;
    }
  });

  async function save() {
    const before = changes.saved;
    saving = true;
    try {
      for (const [i, entry] of entries.entries()) {
        const id = entry.target.group_id!;
        if (JSON.stringify(entry.group) !== JSON.stringify(before[i]?.[0]))
          await saveGroupDeliveryPreferences(id, entry.group);
        for (const [j, row] of entry.rows.entries())
          if (JSON.stringify(row.prefs) !== JSON.stringify(before[i]?.[1][j]))
            await saveGroupBriefingPreferences(id, row.definition.name, row.prefs);
      }
      changes.mark();
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Could not save your delivery settings.');
    } finally {
      saving = false;
    }
  }

  /** A line of the table: a whole group, or one briefing in it. */
  type Line = { entry: Entry; row: Row | null };
  const lines = $derived(
    entries.flatMap((entry): Line[] => [
      { entry, row: null },
      ...entry.rows.map((row) => ({ entry, row })),
    ]),
  );
  const nameOf = ({ entry, row }: Line) =>
    row ? row.definition.title || derivedTitle(row.definition.name) : entry.target.label;
  // What a checkbox mutes, for its name: "every Research briefing", or the one.
  const scopeOf = (line: Line) =>
    line.row ? nameOf(line) : `every ${line.entry.target.label} briefing`;
  const columns: DataTableColumn<Line>[] = [
    { key: 'name', label: 'Briefing', value: nameOf, primary: true },
    {
      key: 'outbound_muted',
      label: 'Mute delivery',
      value: () => null,
      width: '5.5rem',
    },
    {
      key: 'in_app_muted',
      label: 'Mute notices',
      value: () => null,
      width: '5.5rem',
    },
  ];

  useHeaderSave(() => (loaded && !failed ? { dirty: changes.dirty, saving, save } : null));
</script>

{#snippet cell(line: Line, col: DataTableColumn<Line>)}
  {@const { entry, row } = line}
  {#if col.key === 'name'}
    <span class="name" class:within={!!row}>
      <span class="name-icon"><Icon icon={row ? Newspaper : Users} size="sm" /></span>
      <span class:title-card={!row}>{nameOf(line)}</span>
    </span>
    <p class="caption" class:within={!!row}>
      {row ? channelLabel(row.definition.channel) : 'Every briefing, now and later'}
    </p>
  {:else}
    {@const key = col.key as 'outbound_muted' | 'in_app_muted'}
    {@const ariaLabel = `${col.label}${key === 'outbound_muted' ? ' of' : ' for'} ${scopeOf(line)}`}
    {#if row}
      <Checkbox
        checked={entry.group[key] || row.prefs[key]}
        disabled={entry.group[key]}
        onchange={(on) => (row.prefs[key] = on)}
        {ariaLabel}
      />
    {:else}
      <Checkbox bind:checked={entry.group[key]} {ariaLabel} />
    {/if}
  {/if}
{/snippet}

<Card
  title="Group briefings"
  description="Mute the copies sent to you. You stay in the group, and every edition remains readable in Briefings."
>
  {#if failed}
    <p class="caption">Could not load your group delivery settings.</p>
  {:else if loaded && !entries.length}
    <EmptyState size="sm">You are not in any group with briefings.</EmptyState>
  {:else if entries.length}
    <DataTable
      {columns}
      rows={lines}
      {cell}
      rowKey={({ entry, row }) => `${entry.target.group_id}/${row?.definition.id ?? ''}`}
      label="Group briefings"
      bleed
    />
  {/if}
</Card>

<style>
  .name {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    overflow-wrap: anywhere;
  }
  .name-icon {
    display: inline-flex;
    color: var(--accent-amber);
  }
  /* A briefing sits under the group it belongs to. */
  .within {
    padding-inline-start: var(--space-4);
  }
</style>
