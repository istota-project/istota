<script lang="ts">
  import { PageHeader, SettingsLayout } from '@minot/ui';
  import { base } from '$app/paths';
  import { page } from '$app/state';
  import LedgerDetail from '$lib/components/money/LedgerDetail.svelte';

  // One ledger's page, `?name=<ledger>`: a query rather than a path segment,
  // since the app is prerendered and has no dynamic routes.
  const name = $derived(page.url.searchParams.get('name') ?? '');
</script>

<SettingsLayout viewKey={name}>
  <PageHeader
    title={name || 'Ledger'}
    back={{ href: `${base}/money/settings/ledgers`, label: 'Ledgers' }}
    align="start"
    description="What this ledger takes, the accounts it books, and the rules that act in it alone. The rules every ledger shares are on the Transactions page."
  />
  {#key name}
    <LedgerDetail {name} />
  {/key}
</SettingsLayout>
