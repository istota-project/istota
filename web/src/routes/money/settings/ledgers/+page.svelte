<script lang="ts">
  import { SettingsLayout } from '@minot/ui';
  import LedgersCard from '$lib/components/money/LedgersCard.svelte';
  import ImportAccountsCard from '$lib/components/money/ImportAccountsCard.svelte';
  import MonarchProfilesCard from '$lib/components/money/MonarchProfilesCard.svelte';
  import MonarchIntakeCard from '$lib/components/money/MonarchIntakeCard.svelte';

  // Everything that is set per ledger, on one page: the ledgers and what each
  // takes, the accounts an import books against in each, which path Monarch
  // syncs through, and the Monarch profiles that sync into them on the legacy
  // path. Each card loads and writes its own data. The wrappers carry the
  // anchors the Ledgers card's counts link to.
</script>

<SettingsLayout
  title="Ledgers"
  description="Your ledger files, what each takes from a transaction import, and what books into it."
>
  <LedgersCard />
  <div id="import-accounts" class="anchor">
    <ImportAccountsCard />
  </div>
  <div id="monarch" class="anchor">
    <MonarchIntakeCard />
  </div>
  <div id="monarch-profiles" class="anchor">
    <MonarchProfilesCard />
  </div>
</SettingsLayout>

<style>
  .anchor {
    scroll-margin-top: var(--space-4);
  }
</style>
