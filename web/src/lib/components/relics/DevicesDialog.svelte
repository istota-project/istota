<script lang="ts">
  /** Relics → Devices: the browsers that open one relic without signing in. */
  import type { Relic, RelicDevice } from '$lib/api';
  import { Button, EmptyState, Modal, Timestamp } from '@minot/ui';

  let {
    open = $bindable(),
    relic,
    max,
    onAdd,
    onRemove,
  }: {
    open: boolean;
    relic: Relic | null;
    max: number;
    onAdd: (relic: Relic) => void;
    onRemove: (relic: Relic, device: RelicDevice) => void;
  } = $props();

  const devices = $derived(relic?.devices ?? []);
  const full = $derived(devices.length >= max);
</script>

<Modal bind:open title="Devices" description={relic?.title} width="26rem">
  <div class="devices">
    {#if relic && devices.length}
      <p class="description">
        These open this relic without signing in. They get nothing else of yours.
      </p>
      <ul class="divided-list" aria-label="Devices">
        {#each devices as device (device.id)}
          <li class="device">
            <div class="device-text">
              <span>{device.label}</span>
              <span class="caption">
                Added <Timestamp value={device.added_at} /> · last used
                <Timestamp value={device.last_used_at} format="relative" empty="never" />
              </span>
            </div>
            <Button
              variant="secondary"
              size="sm"
              ariaLabel="Remove {device.label}"
              onclick={() => relic && onRemove(relic, device)}>Remove</Button
            >
          </li>
        {/each}
      </ul>
      {#if full}
        <p class="caption">A relic opens on {max} devices at most. Remove one to add another.</p>
      {/if}
    {:else}
      <EmptyState size="sm">
        Add a phone or a tablet, and it opens this relic without signing in.
      </EmptyState>
    {/if}
  </div>

  {#snippet footer()}
    <Button variant="secondary" onclick={() => (open = false)}>Close</Button>
    {#if relic && !relic.missing}
      <Button variant="primary" disabled={full} onclick={() => relic && onAdd(relic)}
        >Add a device</Button
      >
    {/if}
  {/snippet}
</Modal>

<style>
  .devices {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }
  .devices > p {
    margin: 0;
  }
  .device {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-3);
  }
  .device-text {
    display: flex;
    flex-direction: column;
    min-width: 0;
    overflow-wrap: anywhere;
  }
</style>
