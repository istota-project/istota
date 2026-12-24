<script lang="ts">
  import type { Snippet } from 'svelte';
  import { ChevronRight } from '@lucide/svelte';
  import { Icon } from '@minot/ui';
  import { signedColor } from '@minot/ui/ui/signed';
  import type { AccountRow } from '$lib/money/api';
  import {
    accountDirection,
    buildTree,
    displayBalance,
    displayConverted,
    formatDecimal,
    type AccountNode,
  } from '$lib/money/utils/accounts';

  interface Props {
    rows: AccountRow[];
    /** Account-name text; a branch with no match is left out, the rest shown open. */
    filter?: string;
    /** List accounts with nothing in the period (open, but no postings). */
    showEmpty?: boolean;
    onSelect: (fullName: string) => void;
    /** The ledger's operating currency: shows each account's figure in it, in a column of its own. */
    currency?: string;
    /** Rows after the accounts, in the same columns (the balance sheet's translation row). */
    after?: Snippet;
  }

  let { rows, filter = '', showEmpty = false, onSelect, currency, after }: Props = $props();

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

<div class="tree-section" class:has-converted={currency}>
  {#if currency && visibleNodes.length > 0}
    <div class="record-header micro-label tree-header">
      <span class="tree-header-name">Account</span>
      <span class="num">Amount</span>
      <span class="num tree-converted">In {currency}</span>
    </div>
  {/if}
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
      <button
        class="record-name button-reset"
        type="button"
        title={currency ? node.fullName : undefined}
        onclick={() => onSelect(node.fullName)}>{node.name}</button
      >
      {#if node.balance}
        {@const direction = accountDirection(node.fullName)}
        <span
          class="tree-balance num"
          data-direction={direction}
          style:color={direction && signedColor(direction)}
          >{displayBalance(node.balance, node.fullName)}</span
        >
      {:else if currency}
        <span class="tree-balance"></span>
      {/if}
      {#if currency}
        {@const direction = accountDirection(node.fullName)}
        <span
          class="tree-converted num"
          style:color={node.converted != null && direction ? signedColor(direction) : undefined}
        >
          {#if node.converted != null}
            {formatDecimal(displayConverted(node.converted, node.fullName))}
          {:else if node.unconverted.length > 0}
            <span title="Not converted: {node.unconverted.join(', ')}">—</span>
          {/if}
        </span>
      {/if}
    </div>
  {/each}
  {@render after?.()}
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

  /* The row's gap, so each column header lines up over its figures. */
  .tree-header {
    gap: var(--space-1);
  }

  .tree-header-name {
    flex: 1;
  }

  .tree-converted {
    width: 9rem;
    flex-shrink: 0;
    margin-left: var(--space-3);
  }

  /* Two amount columns leave a phone little room: the name gives way first. */
  .has-converted .record-name {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  @media (max-width: 640px) {
    .tree-converted {
      width: 5.5rem;
      margin-left: var(--space-2);
    }
  }
</style>
