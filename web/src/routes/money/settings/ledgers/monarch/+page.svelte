<script lang="ts">
  import { PageHeader, SettingsLayout } from '@minot/ui';
  import { base } from '$app/paths';
  import MonarchSwitch from '$lib/components/money/MonarchSwitch.svelte';
</script>

<SettingsLayout>
  <PageHeader
    title="Move Monarch into the store"
    back={{ href: `${base}/money/settings/ledgers`, label: 'Ledgers' }}
    align="start"
    description="In the store, each Monarch transaction is classified once, like a file import, and booked into every ledger that takes it. The Monarch profiles stop syncing, and there is no switching back."
  />
  <MonarchSwitch />
</SettingsLayout>
