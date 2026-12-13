<script lang="ts">
  import { ChevronRight } from '@lucide/svelte';
  import { Icon } from '@minot/ui';
  import { signedColor } from '@minot/ui/ui/signed';
  import type { AccountRow } from '$lib/money/api';
  import {
    accountDirection,
    buildTree,
    displayBalance,
    type AccountNode,
  } from '$lib/money/utils/accounts';

  interface Props {
    rows: AccountRow[];
    /** Account-name text; a branch with no match is left out, the rest shown open. */
    filter?: string;
    /** List accounts with nothing in the period (open, but no postings). */
    showEmpty?: boolean;
    onSelect: (fullName: string) => void;
  }

  let { rows, filter = '', showEmpty = false, onSelect }: Props = $props();

  let collapsed = $state(new Set<string>());

  const tree = $derived(
    buildTree(showEmpty ? rows : rows.filter((r) => (r['sum(position)'] || '').trim() !== '')),
  );
  const query = $derived(filter.trim().toLowerCase());

  function isOpen(node: AccountNode): boolean {
    return query !== '' || !collapsed.has(node.fullName);
  }

  function toggle(fullName: string) {
    const next = new Set(collapsed);
    if (next.has(fullName)) next.delete(fullName);
    else next.add(fullName);
    collapsed = next;
  }

  // A child's full name starts with its parent's, so a parent that matches
  // brings every account under it along.
  function visible(nodes: AccountNode[]): AccountNode[] {
    const out: AccountNode[] = [];
    for (const node of nodes) {
      const below = visible(node.children);
      if (query && !node.fullName.toLowerCase().includes(query) && below.length === 0) continue;
      out.push(node);
      if (isOpen(node)) out.push(...below);
    }
    return out;
  }

  const visibleNodes = $derived(visible(tree));
</script>

<div class="tree-section">
  {#each visibleNodes as node (node.fullName)}
    <div class="record-row record-row--tree" style="padding-left: {0.75 + node.depth * 1.25}rem">
      {#if node.children.length > 0}
        <button
          class="tree-toggle button-reset"
          type="button"
          aria-label="{node.name} sub-accounts"
          aria-expanded={isOpen(node)}
          onclick={() => toggle(node.fullName)}
        >
          <span class="record-caret" class:is-open={isOpen(node)}
            ><Icon icon={ChevronRight} size="xs" /></span
          >
        </button>
      {:else}
        <span class="tree-toggle" aria-hidden="true"></span>
      {/if}
      <button class="record-name button-reset" type="button" onclick={() => onSelect(node.fullName)}
        >{node.name}</button
      >
      {#if node.balance}
        {@const direction = accountDirection(node.fullName)}
        <span
          class="tree-balance num"
          data-direction={direction}
          style:color={direction && signedColor(direction)}
          >{displayBalance(node.balance, node.fullName)}</span
        >
      {/if}
    </div>
  {/each}
</div>

<style>
  .tree-section {
    padding: var(--space-1) 0 var(--space-2);
  }

  .tree-toggle {
    width: var(--icon-xs);
    flex-shrink: 0;
    display: inline-flex;
    align-items: center;
  }

  .tree-balance {
    margin-left: auto;
  }
</style>
