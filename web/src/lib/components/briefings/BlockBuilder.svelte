<script lang="ts">
  import type { Snippet } from 'svelte';
  import type {
    BriefingBlock,
    BriefingBlockSave,
    BriefingBlockTemplate,
    EmailAccount,
  } from '$lib/api';
  import { deleteBriefingBlock, putBriefingBlock } from '$lib/api';
  import { notifyError } from '@minot/ui/stores/notices';
  import {
    Icon,
    Button,
    Card,
    ConfirmDialog,
    DataTable,
    EmptyState,
    Input,
    KebabMenu,
    Modal,
    type DataTableColumn,
    type KebabItem,
    type SelectOption,
  } from '@minot/ui';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import BlockEditor from './BlockEditor.svelte';
  import BriefingPreview from './BriefingPreview.svelte';
  import { blockIcon, presetIcon } from './sourceIcons';
  import { FEEDS_FAILED_MESSAGE, sourceLabel } from './settings/briefingSettings';

  /** The card that lists a briefing's blocks, and everything that adds or changes one. */

  interface Props {
    title?: string;
    description?: string;
    /** What the list has to say first: sources the briefing cannot use. */
    alerts?: Snippet;
    /** Buttons ahead of the card's own. */
    extraActions?: Snippet;
    empty?: string;
    disabled?: boolean;
    briefingName: string;
    editBlockId?: number | null;
    blocks: BriefingBlock[];
    templates: BriefingBlockTemplate[];
    sourceKinds: string[];
    browseOptions: SelectOption[];
    rssOptions: SelectOption[];
    sharedBlockOptions: SelectOption[];
    feedsAvailable: boolean;
    feedsFailed?: boolean;
    /** The caller stores the whole list: `onChange` is the save, and a refusal
     *  it throws shows in the dialog that asked. Off, each change goes to the
     *  personal blocks endpoint. */
    callerSaves?: boolean;
    /** Sources for written instructions, which no title, format or width applies to. */
    sourcesOnly?: boolean;
    allowSourceDisable?: boolean;
    /** As is blocks are copied with no model, as a group briefing's are. */
    copiesAsIs?: boolean;
    userId?: string;
    fileOptions?: string[];
    calendarOptions?: SelectOption[];
    emailAccounts?: EmailAccount[];
    newsletterAddresses?: string[];
    onChange: (briefingName: string, blocks: BriefingBlock[]) => void | Promise<void>;
  }
  let {
    title = 'Content',
    description,
    alerts,
    extraActions,
    empty = 'No blocks yet. Add a block to start this briefing.',
    disabled = false,
    briefingName,
    editBlockId = null,
    blocks,
    templates,
    sourceKinds,
    browseOptions,
    rssOptions,
    sharedBlockOptions,
    feedsAvailable,
    feedsFailed = false,
    onChange,
    callerSaves = false,
    sourcesOnly = false,
    allowSourceDisable = true,
    copiesAsIs = false,
    userId = '',
    fileOptions = [],
    calendarOptions = [],
    emailAccounts = [],
    newsletterAddresses,
  }: Props = $props();
  const noun = $derived(sourcesOnly ? 'source' : 'block');
  const Noun = $derived(sourcesOnly ? 'Source' : 'Block');
  let picking = $state(false);
  let previewing = $state(false);
  let search = $state('');
  let draft = $state<BriefingBlockSave | null>(null);
  const deleting = createConfirm<BriefingBlock>();
  let busy = $state(false);
  let announcement = $state('');
  const uid = $props.id();
  const filtered = $derived(
    templates.filter((template) =>
      `${template.label} ${template.description}`
        .toLowerCase()
        .includes(search.trim().toLowerCase()),
    ),
  );

  // Presentation only: a template id the client does not know lands in "More".
  const PRESET_GROUPS: { label: string; ids: string[] }[] = [
    { label: 'News', ids: ['feeds', 'websites', 'newsletters', 'markets'] },
    { label: 'Your day', ids: ['my_email', 'calendar', 'tasks', 'reminder'] },
    { label: 'More', ids: ['notes', 'shared', 'custom'] },
  ];
  const groupedPresets = $derived.by(() => {
    const groups = PRESET_GROUPS.map((group) => ({
      label: group.label,
      items: group.ids.flatMap((id) => filtered.filter((template) => template.id === id)),
    }));
    const known = new Set(PRESET_GROUPS.flatMap((group) => group.ids));
    groups[groups.length - 1].items.push(...filtered.filter((template) => !known.has(template.id)));
    return groups.filter((group) => group.items.length);
  });

  function blockPayload(block: BriefingBlock, copy = false): BriefingBlockSave {
    return JSON.parse(
      JSON.stringify({
        ...(!copy ? { id: block.id } : {}),
        briefing_name: briefingName,
        title: `${block.title}${copy ? ' (copy)' : ''}`,
        directive: block.directive ?? '',
        render_mode: block.render_mode,
        options: block.options ?? {},
        sources: block.sources.map((source) => ({
          ...(!copy ? { id: source.id } : {}),
          kind: source.kind,
          config: source.config ?? {},
          enabled: source.enabled,
        })),
      }),
    );
  }

  let openedEditorId = $state<number | null>(null);
  $effect(() => {
    if (!editBlockId || openedEditorId === editBlockId) return;
    const block = blocks.find((item) => item.id === editBlockId);
    if (block) {
      openedEditorId = editBlockId;
      draft = blockPayload(block);
    }
  });

  function unavailable(template: BriefingBlockTemplate): string {
    if (template.block.sources.some((source) => source.kind === 'rss') && !feedsAvailable)
      return feedsFailed ? FEEDS_FAILED_MESSAGE : 'Enable Feeds and subscribe to a feed first.';
    if (
      template.block.sources.some((source) => source.kind === 'shared_block') &&
      !sharedBlockOptions.length
    )
      return 'No shared blocks are available yet.';
    if (
      template.block.sources.some((source) => source.kind === 'my_email') &&
      emailAccounts.length > 0 &&
      !emailAccounts.some((account) => account.available)
    )
      return 'Email is not set up on this installation.';
    return '';
  }

  function choose(template: BriefingBlockTemplate) {
    if (unavailable(template)) return;
    draft = JSON.parse(
      JSON.stringify({
        ...template.block,
        briefing_name: briefingName,
        sources: template.block.sources.map((source) => ({
          ...source,
          config: source.config ?? {},
          enabled: source.enabled !== false,
        })),
      }),
    );
    picking = false;
  }

  function widthLabel(block: BriefingBlock): string {
    const width = (block.options?.presentation as { width?: string } | null)?.width;
    return width === 'wide' ? 'Wide' : width === 'full' ? 'Full width' : 'Automatic';
  }

  const formatLabel = (block: BriefingBlock) =>
    block.render_mode === 'structured' ? 'As is' : 'Summarized';

  function sourceSummary(block: BriefingBlock): string {
    if (!block.sources.length) return 'No sources';
    return block.sources
      .map((source) => {
        const label = sourceLabel(source, {
          feeds: rssOptions,
          sites: browseOptions,
          calendars: calendarOptions,
          accounts: emailAccounts,
        });
        return `${label}${source.enabled ? '' : ' (off)'}`;
      })
      .join(' · ');
  }

  const columns = $derived<DataTableColumn<BriefingBlock>[]>([
    { key: 'block', label: Noun, value: (b) => b.title, primary: true, width: '16rem' },
    { key: 'sources', label: 'Reads', value: sourceSummary, cardHidden: true },
    ...(sourcesOnly
      ? []
      : ([
          { key: 'format', label: 'Format', value: formatLabel, width: '8rem', cardHidden: true },
          { key: 'width', label: 'Width', value: widthLabel, width: '7rem', cardHidden: true },
        ] as DataTableColumn<BriefingBlock>[])),
    {
      key: 'actions',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ]);

  let nextDraftId = 0;
  async function persistBlock(payload: BriefingBlockSave): Promise<BriefingBlock> {
    if (!callerSaves) return (await putBriefingBlock(payload)).block;
    let id = Math.max(
      nextDraftId,
      ...blocks.flatMap((block) => [block.id, ...block.sources.map((source) => source.id)]),
    );
    const saved = {
      id: payload.id ?? ++id,
      briefing_name: briefingName,
      position: blocks.length,
      title: payload.title ?? '',
      directive: payload.directive ?? '',
      render_mode: payload.render_mode ?? 'synthesis',
      options: payload.options ?? {},
      sources: (payload.sources ?? []).map((source, position) => ({
        ...source,
        id: source.id ?? ++id,
        position,
        config: source.config ?? {},
        enabled: source.enabled !== false,
      })),
    };
    nextDraftId = id;
    return saved;
  }

  async function save(payload: BriefingBlockSave) {
    const name = briefingName;
    const previous = blocks;
    const saved = await persistBlock(payload);
    await onChange(
      name,
      payload.id
        ? previous.map((block) => (block.id === saved.id ? saved : block))
        : [...previous, saved],
    );
    draft = null;
  }

  async function move(block: BriefingBlock, direction: number) {
    if (busy) return;
    const index = blocks.findIndex((item) => item.id === block.id);
    const next = index + direction;
    if (next < 0 || next >= blocks.length) return;
    const name = briefingName;
    const ordered = [...blocks];
    [ordered[index], ordered[next]] = [ordered[next], ordered[index]];
    busy = true;
    try {
      if (!callerSaves)
        await putBriefingBlock({
          reorder: { briefing_name: name, ordered_ids: ordered.map((item) => item.id) },
        });
      await onChange(
        name,
        ordered.map((item, position) => ({ ...item, position })),
      );
      announcement = `${block.title} moved to position ${next + 1} of ${ordered.length}`;
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Could not save the order.');
    } finally {
      busy = false;
    }
  }

  async function duplicate(block: BriefingBlock) {
    if (busy) return;
    if (block.sources.length === 0) {
      notifyError('Add a source to this block before duplicating it.');
      return;
    }
    busy = true;
    try {
      const name = briefingName;
      const payload = blockPayload(block, true);
      const previous = blocks;
      const saved = await persistBlock(payload);
      await onChange(name, [...previous, saved]);
    } catch (e) {
      notifyError(e instanceof Error ? e.message : `Could not duplicate the ${noun}.`);
    } finally {
      busy = false;
    }
  }

  // A refusal rejects into the confirmation dialog, which stays open to show it.
  async function remove(target: BriefingBlock) {
    const name = briefingName;
    const previous = blocks;
    busy = true;
    try {
      if (!callerSaves) await deleteBriefingBlock(target.id);
      await onChange(
        name,
        previous.filter((block) => block.id !== target.id),
      );
    } finally {
      busy = false;
    }
  }

  function menu(block: BriefingBlock): KebabItem[] {
    const index = blocks.indexOf(block);
    const locked = busy || disabled;
    return [
      {
        label: 'Edit',
        disabled: locked,
        onSelect: () => {
          draft = blockPayload(block);
        },
      },
      {
        label: 'Move up',
        disabled: locked || index === 0,
        onSelect: () => {
          void move(block, -1);
        },
      },
      {
        label: 'Move down',
        disabled: locked || index === blocks.length - 1,
        onSelect: () => {
          void move(block, 1);
        },
      },
      {
        label: 'Duplicate',
        disabled: locked,
        onSelect: () => {
          void duplicate(block);
        },
      },
      {
        label: 'Delete',
        disabled: locked,
        danger: true,
        onSelect: () => deleting.ask(block),
      },
    ];
  }
</script>

{#snippet cell(block: BriefingBlock, col: DataTableColumn<BriefingBlock>)}
  {#if col.key === 'block'}
    <span class="block-name">
      <span class="block-icon"><Icon icon={blockIcon(block.sources)} size="sm" /></span>
      <span class="title-card">{block.title}</span>
    </span>
    <p class="caption card-only">{sourceSummary(block)}</p>
    {#if !sourcesOnly}
      <p class="caption card-only">
        {formatLabel(block)}{widthLabel(block) === 'Automatic' ? '' : ` · ${widthLabel(block)}`}
      </p>
    {/if}
  {:else if col.key === 'actions'}
    <KebabMenu items={menu(block)} ariaLabel={`Actions for ${block.title}`} />
  {:else if col.key === 'sources'}
    <span class="block-sources">{sourceSummary(block)}</span>
  {:else}
    <span class="muted">{col.value(block)}</span>
  {/if}
{/snippet}

<div role="status" aria-live="polite" class="visually-hidden">{announcement}</div>
<Card {title} {description}>
  {#snippet actions()}
    {@render extraActions?.()}
    {#if !callerSaves && blocks.length}
      <Button
        variant="secondary"
        size="sm"
        onclick={() => {
          previewing = true;
        }}
        disabled={busy || disabled}>Preview</Button
      >
    {/if}
    <Button
      variant="secondary"
      size="sm"
      onclick={() => {
        search = '';
        picking = true;
      }}
      disabled={busy || disabled}>Add {noun}</Button
    >
  {/snippet}
  {@render alerts?.()}
  {#if blocks.length === 0}
    <EmptyState size="sm">{empty}</EmptyState>
  {:else}
    <DataTable
      {columns}
      rows={blocks}
      {cell}
      rowKey={(b) => b.id}
      label={`Briefing ${noun}s`}
      bleed
      cards
    />
  {/if}
</Card>

{#if picking}
  <Modal
    open={true}
    title={`Add ${noun}`}
    width="640px"
    onOpenChange={(next) => {
      picking = next;
    }}
  >
    <Input
      type="search"
      bind:value={search}
      aria-label="Search presets"
      placeholder="Search presets"
    />
    {#each groupedPresets as group (group.label)}
      <section class="preset-group" aria-labelledby={`${uid}-group-${group.label}`}>
        <h3 class="micro-label" id={`${uid}-group-${group.label}`}>{group.label}</h3>
        <ul class="preset-grid">
          {#each group.items as template (template.id)}
            {@const reason = unavailable(template)}
            {@const PresetIcon = presetIcon(template.block.sources)}
            <li>
              <button
                type="button"
                class="preset"
                onclick={() => choose(template)}
                disabled={!!reason}
                aria-labelledby={`${uid}-${template.id}-label`}
                aria-describedby={`${uid}-${template.id}-desc`}
              >
                <span class="preset-icon" aria-hidden="true"
                  ><Icon icon={PresetIcon} size="lg" /></span
                >
                <span class="preset-text">
                  <span class="preset-label" id={`${uid}-${template.id}-label`}
                    >{template.label}</span
                  >
                  <span
                    class="caption preset-desc"
                    class:unavailable={!!reason}
                    id={`${uid}-${template.id}-desc`}>{reason || template.description}</span
                  >
                </span>
              </button>
            </li>
          {/each}
        </ul>
      </section>
    {/each}
    {#if !filtered.length}<EmptyState size="sm">No matching presets.</EmptyState>{/if}
    {#snippet footer()}<Button
        variant="secondary"
        onclick={() => {
          picking = false;
        }}>Cancel</Button
      >{/snippet}
  </Modal>
{/if}

{#if draft}
  <BlockEditor
    initial={draft}
    savedBlocks={blocks}
    {sourceKinds}
    {browseOptions}
    {rssOptions}
    {sharedBlockOptions}
    {feedsAvailable}
    {feedsFailed}
    allowPreview={!callerSaves}
    {sourcesOnly}
    {allowSourceDisable}
    {copiesAsIs}
    {userId}
    {fileOptions}
    {calendarOptions}
    {emailAccounts}
    {newsletterAddresses}
    onSave={save}
    onCancel={() => {
      draft = null;
    }}
  />
{/if}

{#if previewing}
  <BriefingPreview
    {briefingName}
    {blocks}
    onClose={() => {
      previewing = false;
    }}
  />
{/if}

{#if deleting.target}
  {@const target = deleting.target}
  <ConfirmDialog
    bind:open={deleting.open}
    title={`Delete ${noun}`}
    busyLabel="Deleting…"
    message={`Are you sure you want to delete the ${noun} "${target.title}"? Existing editions remain available.`}
    onConfirm={() => remove(target)}
  />
{/if}

<style>
  .block-name {
    display: flex;
    gap: var(--space-2);
    min-width: 0;
    overflow-wrap: anywhere;
  }
  /* One line tall, so it sits on the first line of a title that wraps. */
  .block-icon {
    display: inline-flex;
    align-items: center;
    flex: none;
    height: 1lh;
    color: var(--accent-amber);
  }
  .block-sources {
    overflow-wrap: anywhere;
  }
  .preset-group {
    margin-top: var(--space-4);
  }
  .preset-group h3 {
    margin: 0 0 var(--space-2);
  }
  .preset-grid {
    list-style: none;
    padding: 0;
    margin: 0;
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(15rem, 1fr));
    gap: var(--space-2);
  }
  .preset-grid li {
    display: flex;
  }
  .preset-grid li:last-child:nth-child(odd) {
    grid-column: 1 / -1;
  }
  /* Tall enough for a two-line description, so every tile is one height across
     groups and widths; a shorter one sits in the middle of it. */
  .preset {
    flex: 1;
    display: flex;
    align-items: center;
    gap: var(--space-3);
    min-height: 5rem;
    padding: var(--space-3);
    font: inherit;
    line-height: var(--leading-snug);
    text-align: left;
    color: var(--text-primary);
    background: var(--surface-base);
    border: 1px solid var(--border-default);
    border-radius: var(--radius-card);
    cursor: pointer;
    transition:
      border-color var(--transition-fast),
      background var(--transition-fast);
  }
  .preset:hover:not(:disabled) {
    border-color: var(--border-hover);
    background: var(--hover-bg);
  }
  .preset:disabled {
    cursor: not-allowed;
  }
  .preset:disabled .preset-icon,
  .preset:disabled .preset-label {
    opacity: var(--disabled-opacity);
  }
  .preset-icon {
    flex: none;
    display: grid;
    place-items: center;
    width: 2rem;
    height: 2rem;
    border-radius: var(--radius-md);
    background: var(--surface-badge);
    color: var(--accent-amber);
  }
  .preset-text {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    min-width: 0;
  }
  .preset-label {
    font-size: var(--text-sm);
    font-weight: var(--weight-semibold);
  }
  .preset-desc {
    display: -webkit-box;
    -webkit-box-orient: vertical;
    -webkit-line-clamp: 2;
    line-clamp: 2;
    overflow: hidden;
  }
  .preset-desc.unavailable {
    color: var(--status-warn-fg);
  }
</style>
