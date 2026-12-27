<script lang="ts">
  import { getMoneyServices } from '$lib/money/settingsContext';
  import { MonarchConnectionCard, ServiceCard } from '$lib/components/settings';
  import { SettingsLayout } from '@minot/ui';

  const moneyServices = getMoneyServices();
</script>

<SettingsLayout title="Connections" description="The services money reads from.">
  {#each moneyServices.services as svc (svc.service)}
    {#if svc.custom_ui && svc.service === 'monarch'}
      <MonarchConnectionCard service={svc} onChanged={moneyServices.reload} />
    {:else}
      <ServiceCard service={svc} onChanged={moneyServices.reload} />
    {/if}
  {/each}
</SettingsLayout>
