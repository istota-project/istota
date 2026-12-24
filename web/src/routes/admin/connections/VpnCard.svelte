<script lang="ts">
  import { base } from '$app/paths';
  import type { AdminVpnConnection } from '$lib/api';
  import { Alert, Button, EmptyState, Timestamp } from '@minot/ui';
  import { Waypoints } from '@lucide/svelte';
  import CheckResult from './CheckResult.svelte';
  import ConnectionCard from './ConnectionCard.svelte';
  import { createConnectionCheck } from './connectionCheck.svelte';

  interface Props {
    connection: AdminVpnConnection;
    /** Re-read `/admin/connections` once the daemon has answered a run. */
    onchecked: () => Promise<void> | void;
  }

  let { connection, onchecked }: Props = $props();

  const checkNow = createConnectionCheck(() => onchecked());

  /** The card shows status; `[vpn]` is edited in Configuration. */
  const configureHref = `${base}/admin/config?section=vpn`;

  const PROVIDERS: Record<string, string> = {
    airvpn: 'AirVPN',
    fastestvpn: 'FastestVPN',
    ivpn: 'IVPN',
    mullvad: 'Mullvad',
    nordvpn: 'NordVPN',
    protonvpn: 'Proton VPN',
    surfshark: 'Surfshark',
    windscribe: 'Windscribe',
    custom: 'Another WireGuard server',
  };

  const BADGE = {
    disabled: { variant: 'neutral', label: 'Off' },
    incomplete: { variant: 'warn', label: 'Setup incomplete' },
    unchecked: { variant: 'neutral', label: 'Not checked' },
    old: { variant: 'neutral', label: 'Not checked recently' },
    ok: { variant: 'success', label: 'Working' },
    warn: { variant: 'warn', label: 'Warning' },
    fail: { variant: 'danger', label: 'Failed' },
  } as const;

  let check = $derived(connection.check);
  // Only a recent passing check says the VPN works; complete settings do not.
  let standing = $derived.by((): keyof typeof BADGE => {
    if (connection.status !== 'configured') return connection.status;
    if (check === null || check.status === 'skip') return 'unchecked';
    if (check.status === 'ok' && check.stale) return 'old';
    return check.status;
  });

  let provider = $derived(PROVIDERS[connection.provider] ?? (connection.provider || 'Not set'));

  // `relays` wins over the wider settings, and another server is its own exit.
  let leavesFrom = $derived.by(() => {
    if (connection.provider === 'custom') return connection.endpoint || 'Not set';
    if (connection.relays.length > 0) return connection.relays.join(' or ');
    const places = [connection.cities, connection.countries].filter((names) => names.length > 0);
    return places.map((names) => names.join(' or ')).join(', ') || 'Any country';
  });

  let missingKeys = $derived(connection.missing_keys.map((key) => `${key} key`).join(' and the '));

  function keyLabel(isSet: boolean | null): string {
    if (isSet === null) return 'Unknown';
    return isSet ? 'Set' : 'Not set';
  }
</script>

<ConnectionCard
  testid="vpn-card"
  title={connection.label}
  subtitle="Reads some websites from another address or country"
  icon={Waypoints}
  badge={BADGE[standing]}
  actions={connection.status === 'disabled' ? undefined : actions}
>
  {#if connection.status === 'disabled'}
    <div class="wide">
      <EmptyState actionLabel="Configure" actionHref={configureHref}>
        The VPN is off. Every website is read from this server's own address.
      </EmptyState>
    </div>
  {:else}
    {#if connection.status === 'incomplete'}
      <Alert appearance="inline" variant="warn" class="wide">
        <div class="problem" data-testid="vpn-problem">
          <p>The VPN cannot start, so reads of the websites that use it fail.</p>
          {#if connection.problem}
            <p>{connection.problem}</p>
          {/if}
          {#if missingKeys}
            <p>The {missingKeys} {connection.missing_keys.length > 1 ? 'are' : 'is'} not set.</p>
          {/if}
        </div>
      </Alert>
    {:else}
      <div class="panel" data-testid="vpn-check">
        <h3 class="micro-label">{standing === 'ok' ? 'Current exit' : 'Last check'}</h3>
        <CheckResult
          {check}
          empty="Not checked since the last restart. The first check runs a few minutes after one, and Check now runs it at once."
          remedyTestid="vpn-remedy"
        />
        {#if check?.at}
          <p class="caption">checked <Timestamp value={check.at} format="relative" /></p>
        {/if}
        {#if check?.stale}
          <p class="stale">the daemon's last report is old</p>
        {/if}
      </div>
    {/if}

    <div class="panel">
      <h3 class="micro-label">Settings</h3>
      <dl class="kv">
        <dt>Provider</dt>
        <dd>{provider}</dd>
        <dt>{connection.provider === 'custom' ? 'Server' : 'Leave from'}</dt>
        <dd>{leavesFrom}</dd>
        <dt>Private key</dt>
        <dd>{keyLabel(connection.key_set)}</dd>
        {#if connection.preshared_key_set || connection.missing_keys.includes('preshared')}
          <dt>Preshared key</dt>
          <dd>{keyLabel(connection.preshared_key_set)}</dd>
        {/if}
      </dl>
    </div>

    <div class="panel">
      <h3 class="micro-label">Websites that use it</h3>
      {#if connection.hosts.length > 0}
        <ul class="hosts list-reset hstack wrap">
          {#each connection.hosts as host (host)}
            <li class="code-chip">{host}</li>
          {/each}
        </ul>
        <p class="caption">And their subdomains. Every other website is read directly.</p>
      {:else}
        <p class="caption">None are listed, so nothing uses the VPN.</p>
      {/if}
    </div>

    {#if checkNow.unanswered}
      <Alert appearance="inline" variant="warn" role="status" class="wide">
        The daemon has not answered the request yet. Check that it is running.
      </Alert>
    {/if}
  {/if}
</ConnectionCard>

{#snippet actions()}
  <Button variant="secondary" href={configureHref}>Configure</Button>
  {#if connection.status === 'configured'}
    <Button
      variant="secondary"
      onclick={checkNow.run}
      loading={checkNow.checking}
      loadingLabel="Checking…">Check now</Button
    >
  {/if}
{/snippet}

<style>
  .problem {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    overflow-wrap: anywhere;
  }

  .problem p,
  .panel p {
    margin: 0;
  }

  .hosts > li {
    overflow-wrap: anywhere;
  }

  .stale {
    font-size: var(--text-xs);
    color: var(--status-warn-fg);
  }
</style>
