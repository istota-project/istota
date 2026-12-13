<script lang="ts">
  import { Search } from '@lucide/svelte';
  import { Checkbox, Icon, Input } from '@minot/ui';
  import { accountFilter, showEmptyAccounts } from '$lib/money/stores/accounts';
</script>

<div class="toolbar control-row statement-toolbar">
  {#snippet searchIcon()}<Icon icon={Search} size="sm" />{/snippet}
  <Input
    type="search"
    size="toolbar"
    clearable
    prefix={searchIcon}
    class="statement-filter"
    aria-label="Filter accounts"
    placeholder="Filter accounts..."
    value={$accountFilter}
    oninput={(e) => accountFilter.set(e.currentTarget.value)}
  />
  <Checkbox
    label="Show empty accounts"
    tone="muted"
    checked={$showEmptyAccounts}
    onchange={(checked) => showEmptyAccounts.set(checked)}
  />
</div>

<style>
  .statement-toolbar {
    margin-bottom: var(--space-2);
  }

  .statement-toolbar :global(.statement-filter) {
    flex: 0 1 16rem;
    min-width: 0;
  }
</style>
