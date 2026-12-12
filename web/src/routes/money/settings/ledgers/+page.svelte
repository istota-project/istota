<script lang="ts">
  import { SettingsLayout } from '@minot/ui';
  import LedgersCard from '$lib/components/money/LedgersCard.svelte';
  import ImportAccountsCard from '$lib/components/money/ImportAccountsCard.svelte';
  import MonarchCard from '$lib/components/money/MonarchCard.svelte';

  // Each card loads and writes its own data. The wrappers carry the anchors a
  // ledger's page links to.
</script>

<SettingsLayout
  title="Ledgers"
  description="Your ledger files, what each takes from an import, and the accounts imports book against."
>
  <LedgersCard />
  <div id="import-accounts" class="anchor">
    <ImportAccountsCard />
  </div>
  <div id="monarch" class="anchor">
    <MonarchCard />
  </div>
</SettingsLayout>

<style>
  .anchor {
    scroll-margin-top: var(--space-4);
  }
</style>
