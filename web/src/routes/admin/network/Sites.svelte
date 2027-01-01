<script lang="ts">
  import type { SiteRule } from '$lib/api';
  import { EVERYONE, RULE, named, removal } from '$lib/admin/sites';
  import {
    Badge,
    Button,
    Card,
    ConfirmDialog,
    DataTable,
    EmptyState,
    KebabMenu,
    Timestamp,
    type DataTableColumn,
  } from '@minot/ui';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';

  let {
    sites,
    onadd,
    onremove,
  }: {
    sites: SiteRule[];
    onadd: () => void;
    /** A rejection stays in the dialog, with its message. */
    onremove: (site: SiteRule) => void | Promise<void>;
  } = $props();

  const removing = createConfirm<SiteRule>();

  const who = (site: SiteRule) => site.user?.display_name ?? EVERYONE;

  const columns: DataTableColumn<SiteRule>[] = [
    { key: 'site', label: 'Site', value: (s) => s.host, grow: true, primary: true },
    {
      key: 'rule',
      label: 'Rule',
      value: (s) => RULE[s.rule].done,
      width: '6rem',
      cardHidden: true,
    },
    { key: 'for', label: 'For', value: who, width: '8rem', cardHidden: true },
    {
      key: 'by',
      label: 'Set by',
      value: (s) => s.set_by?.display_name,
      width: '8rem',
      class: 'col-set',
      cardHidden: true,
    },
    {
      key: 'at',
      label: 'Date',
      value: (s) => s.set_at,
      width: '8rem',
      class: 'col-set',
      cardHidden: true,
    },
    {
      key: 'actions',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ];
</script>

{#snippet ruleBadge(site: SiteRule)}
  <Badge
    size="sm"
    variant={site.rule === 'block' ? 'danger' : site.blocked_by ? 'neutral' : 'success'}
  >
    {RULE[site.rule].done}
  </Badge>
{/snippet}

{#snippet cell(site: SiteRule, col: DataTableColumn<SiteRule>)}
  {#if col.key === 'site'}
    <span class="site">
      <span class="title-card host">{site.host}</span>
      <span class="card-only">{@render ruleBadge(site)}</span>
    </span>
    {#if site.blocked_by}
      <p class="caption">No effect, blocked by {site.blocked_by}</p>
    {/if}
    {#if site.note}<p class="caption">{site.note}</p>{/if}
    <p class="caption" class:set={site.set_by} class:card-only={!site.set_by}>
      <span class="card-only">{who(site)}{site.set_by ? ' · ' : ''}</span>
      {#if site.set_by}Set by {site.set_by.display_name}, <Timestamp value={site.set_at} />{/if}
    </p>
  {:else if col.key === 'rule'}
    {@render ruleBadge(site)}
  {:else if col.key === 'at'}
    <Timestamp value={site.set_at} empty="—" />
  {:else if col.key === 'actions'}
    <KebabMenu
      items={[{ label: 'Remove', danger: true, onSelect: () => removing.ask(site) }]}
      ariaLabel="Actions for {named(site)}"
    />
  {:else}
    {col.value(site) ?? '—'}
  {/if}
{/snippet}

<div class="sites">
  <Card title="Allowed and blocked sites">
    {#snippet status()}
      {#if sites.length}<span class="caption num">{sites.length}</span>{/if}
    {/snippet}
    {#snippet actions()}
      <Button variant="pill" size="sm" onclick={onadd}>Add site</Button>
    {/snippet}
    {#if sites.length}
      <DataTable
        {columns}
        rows={sites}
        {cell}
        rowKey={(s) => `${s.rule} ${s.host} ${s.user?.user_id ?? ''}`}
        label="Allowed and blocked sites"
        bleed
        cards
      />
    {:else}
      <EmptyState size="sm">No sites are allowed or blocked.</EmptyState>
    {/if}
  </Card>
</div>

<ConfirmDialog
  bind:open={removing.open}
  title="Remove site"
  message={removing.target
    ? `Are you sure you want to remove ${removing.target.host}? ${removal(removing.target, sites)}`
    : ''}
  confirmLabel="Remove"
  busyLabel="Removing…"
  onConfirm={() => (removing.target ? onremove(removing.target) : undefined)}
/>

<style>
  .site {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-1) var(--space-2);
  }
  .host {
    overflow-wrap: anywhere;
  }
  /* Stands in for the two columns that go. */
  .set {
    display: none;
  }
  @container (max-width: 52rem) {
    .sites :global(.col-set) {
      display: none;
    }
    .set {
      display: block;
    }
  }
</style>
