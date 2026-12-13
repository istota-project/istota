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
    description="Today each Monarch profile syncs into one ledger on its own. After this, Monarch transactions are stored once, given one category, and booked into every ledger that wants them, the same way a Fidelity import is. Work through the steps in order; each one is checked against Monarch as you go."
  />
  <MonarchSwitch />
</SettingsLayout>
