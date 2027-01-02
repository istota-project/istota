<script lang="ts">
  import { base } from '$app/paths';
  import type { FeedAddress, FeedSource } from '$lib/api';
  import FirstLine from '$lib/components/workspace/FirstLine.svelte';
  import { heldText } from '$lib/feeds/mailSources';
  import { Alert, Button, CopyButton, Disclosure, KebabMenu, Timestamp } from '@minot/ui';

  /** The addresses of one source: those that take mail, then those turned off. */
  interface Props {
    source: FeedSource;
    /** Whether this server makes addresses, and so has an Aliases card to link to. */
    available: boolean;
    /** An address is being made. */
    adding: boolean;
    onAdd: () => void;
    onTurnOff: (address: FeedAddress) => void;
  }

  let { source, available, adding, onAdd, onTurnOff }: Props = $props();

  const live = $derived(source.addresses.filter((a) => a.status !== 'revoked'));
  const off = $derived(source.addresses.filter((a) => a.status === 'revoked'));
</script>

<!-- A long address breaks after its @ before it breaks inside a word. -->
{#snippet breakable(address: string)}
  {@const at = address.indexOf('@') + 1}{address.slice(0, at)}<wbr />{address.slice(at)}
{/snippet}

{#snippet facts(address: FeedAddress)}
  <p class="caption">
    {#if address.last_received_at}Last mail <Timestamp
        value={address.last_received_at}
        format="relative"
      />{:else}No mail yet{/if}{#if address.held}{' · '}{#if available}<a
          href="{base}/settings/email?alias={address.id}"
          aria-label="{heldText(address.held)} for {address.address}">{heldText(address.held)}</a
        >{:else}{heldText(address.held)}{/if}{/if}
  </p>
{/snippet}

{#if live.length}
  <ul class="divided-list" aria-label="Addresses of {source.label}">
    {#each live as address (address.id)}
      <li class="row">
        <div class="what">
          <div class="address">
            <span class="mono">{@render breakable(address.address)}</span>
            <CopyButton
              text={address.address}
              label="Copy {address.address}"
              copiedLabel="Address copied"
            />
          </div>
          {@render facts(address)}
        </div>
        {#if live.length > 1}
          <FirstLine>
            <KebabMenu
              items={[{ label: 'Turn off', danger: true, onSelect: () => onTurnOff(address) }]}
              ariaLabel="Actions for {address.address}"
            />
          </FirstLine>
        {/if}
      </li>
    {/each}
  </ul>
{:else if available}
  <Alert appearance="inline" variant="warn">
    {source.addresses.length ? 'Every address is turned off' : 'There is no address'}, so nothing
    new arrives.
    {#snippet actions()}
      <Button variant="secondary" size="sm" loading={adding} loadingLabel="Making…" onclick={onAdd}
        >Make an address</Button
      >
    {/snippet}
  </Alert>
{/if}

{#if off.length}
  <Disclosure summary="Turned off ({off.length})">
    <ul class="divided-list" aria-label="Turned off addresses of {source.label}">
      {#each off as address (address.id)}
        <li class="what">
          <span class="address mono"><span>{@render breakable(address.address)}</span></span>
          {@render facts(address)}
        </li>
      {/each}
    </ul>
  </Disclosure>
{/if}

<style>
  p {
    margin: 0;
  }
  .row {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: var(--space-3);
  }
  .what {
    min-width: 0;
  }
  .address {
    display: flex;
    align-items: center;
    gap: var(--space-1);
    font-size: var(--text-sm);
    overflow-wrap: anywhere;
  }
</style>
