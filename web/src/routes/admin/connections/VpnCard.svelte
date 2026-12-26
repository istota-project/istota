<script lang="ts">
  import { base } from '$app/paths';
  import type { AdminVpnConnection } from '$lib/api';
  import { Alert, Button, EmptyState, Timestamp } from '@minot/ui';
  import {
    VPN_PARTS,
    VPN_PROVIDERS,
    VPN_WHEN_DOWN,
    vpnExit,
    vpnNamedExits,
    vpnParts,
  } from '$lib/vpn';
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

  const BADGE = {
    disabled: { variant: 'neutral', label: 'Off' },
    incomplete: { variant: 'warn', label: 'Setup incomplete' },
    suspended: { variant: 'warn', label: 'Suspended' },
    failing: { variant: 'warn', label: 'Not connected' },
    unchecked: { variant: 'neutral', label: 'Not checked' },
    old: { variant: 'neutral', label: 'Not checked recently' },
    ok: { variant: 'success', label: 'Working' },
    warn: { variant: 'warn', label: 'Warning' },
    fail: { variant: 'danger', label: 'Failed' },
  } as const;

  let check = $derived(connection.check);
  let outage = $derived(connection.suspension);
  let outageReason = $derived(outage?.reason.replace(/\.$/, '') ?? '');
  // The server stops counting at 20.
  let serversTried = $derived(
    outage && outage.servers_tried >= 20 ? '20 or more' : outage?.servers_tried || 'None',
  );
  // Only a recent passing check says the VPN works; complete settings do not.
  let standing = $derived.by((): keyof typeof BADGE => {
    if (connection.status !== 'configured') return connection.status;
    if (outage?.phase === 'failing') return 'failing';
    if (check === null || check.status === 'skip') return 'unchecked';
    if (check.status === 'ok' && check.stale) return 'old';
    return check.status;
  });

  let provider = $derived(VPN_PROVIDERS[connection.provider] ?? (connection.provider || 'Not set'));

  let leavesFrom = $derived(vpnExit(connection));

  let unused = $derived(connection.uses.length === 0);
  let direct = $derived(
    vpnParts(Object.keys(VPN_PARTS).filter((part) => !connection.uses.includes(part))),
  );

  let exits = $derived(vpnNamedExits(connection.exits, connection.host_exits));
  let ownExit = $derived(Object.keys(connection.host_exits).length > 0);
  let listed = $derived(connection.all_sites || connection.hosts.length > 0);
  // `browse --exit`: a page read through an exit that a task names.
  let browserAsks = $derived(
    connection.uses.includes('browser') && Object.keys(connection.exits).length > 0,
  );

  let missingKeys = $derived(connection.missing_keys.map((key) => `${key} key`).join(' and the '));

  function keyLabel(isSet: boolean | null): string {
    if (isSet === null) return 'Unknown';
    return isSet ? 'Set' : 'Not set';
  }

  function sentence(text: string): string {
    return `${text.charAt(0).toUpperCase()}${text.slice(1)}.`;
  }
</script>

<ConnectionCard
  testid="vpn-card"
  title={connection.label}
  subtitle="Reads websites from another address or country"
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
          {#if unused}
            <p>The VPN cannot start. Nothing uses it, so every website is read directly.</p>
          {:else}
            <p>The VPN cannot start, so reads of the websites that use it fail.</p>
          {/if}
          {#if connection.problem}
            <p>{connection.problem}</p>
          {/if}
          {#if missingKeys}
            <p>The {missingKeys} {connection.missing_keys.length > 1 ? 'are' : 'is'} not set.</p>
          {/if}
        </div>
      </Alert>
    {:else if connection.status === 'suspended' && outage}
      <Alert appearance="inline" variant="warn" class="wide">
        <div class="problem" data-testid="vpn-outage">
          <p>The VPN is suspended: {outageReason}.</p>
          {#if outage.direct}
            <p>
              The websites that use it are read directly, from this server's own address, until it
              is back.
            </p>
          {:else}
            <p>Reads of the websites that use it are blocked until it is back.</p>
          {/if}
        </div>
      </Alert>
      <div class="panel" data-testid="vpn-next-try">
        <h3 class="micro-label">Outage</h3>
        <dl class="kv">
          <dt>Down since</dt>
          <dd><Timestamp value={outage.since} format="datetime" /></dd>
          <dt>Servers tried</dt>
          <dd>{serversTried}</dd>
          <dt>Next try</dt>
          <dd>
            <Timestamp
              value={outage.next_retry_at}
              format="datetime"
              empty="Once the problem is corrected"
            />
          </dd>
        </dl>
        <p class="caption">
          {#if outage.next_retry_at}
            To try it now, run <code>istota-stack vpn resume</code> on the VM.
          {:else}
            After correcting it, <code>istota-stack vpn resume</code> on the VM tries it at once.
          {/if}
        </p>
      </div>
    {:else}
      {#if outage}
        <Alert appearance="inline" variant="warn" class="wide">
          <div class="problem" data-testid="vpn-outage">
            <p>
              The VPN is down: {outageReason}. First noticed <Timestamp
                value={outage.since}
                format="relative"
              />.
            </p>
            <p>
              The server restarts it, and suspends it if that does not help. Until then, reads of
              the websites that use it fail.
            </p>
          </div>
        </Alert>
      {/if}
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
        <dt>Used by</dt>
        <dd>{vpnParts(connection.uses) || 'Nothing'}</dd>
        <dt>{connection.provider === 'custom' ? 'Server' : 'Leave from'}</dt>
        <dd>{leavesFrom}</dd>
        {#if connection.exits_supported}
          <dt>Owned servers only</dt>
          <dd>{connection.owned_only ? 'Yes' : 'No'}</dd>
        {/if}
        <dt>If it stays down</dt>
        <dd>{VPN_WHEN_DOWN[connection.when_down] ?? connection.when_down}</dd>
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
      {#if unused}
        <p class="caption">Nothing uses the VPN, so every website is read directly.</p>
      {:else if connection.all_sites}
        <p>All websites</p>
      {:else if connection.hosts.length > 0}
        {@render sites(connection.hosts)}
        <p class="caption">
          {#if ownExit}
            And their subdomains, and the websites with an exit of their own. Every other website is
            read directly.
          {:else}
            And their subdomains. Every other website is read directly.
          {/if}
        </p>
      {:else if ownExit}
        <p class="caption">
          Only the ones with an exit of their own. Every other website is read directly.
        </p>
      {:else if browserAsks}
        <p class="caption">
          None are listed. The VPN is used only for a page that a task opens through a named exit.
        </p>
      {:else}
        <p class="caption">None are listed, so nothing uses the VPN.</p>
      {/if}
      {#if !unused && connection.direct_hosts.length > 0 && (listed || ownExit)}
        <p class="caption">Except these and their subdomains:</p>
        {@render sites(connection.direct_hosts)}
      {/if}
      {#if !unused && direct && (listed || ownExit)}
        <p class="caption">Read directly for: {direct}.</p>
      {/if}
    </div>

    {#if !unused && exits.length > 0}
      <div class="panel wide" data-testid="vpn-exits">
        <h3 class="micro-label">Named exits</h3>
        {#if !connection.exits_supported}
          <Alert appearance="inline" variant="warn">
            Named exits work with Mullvad only, so reads through the ones below fail.
          </Alert>
        {/if}
        <dl class="kv exits">
          {#each exits as exit (exit.name)}
            <dt>{exit.name || 'No valid name'}</dt>
            <dd class="exit">
              {#if exit.kind === 'default'}
                <span>The VPN's own exit</span>
              {:else if exit.kind === 'unknown'}
                <span class="stale">
                  {exit.name
                    ? 'No exit has this name, so reads through it fail.'
                    : 'These websites name no exit, so reads of them fail.'}
                </span>
              {:else}
                {#if exit.place}
                  <span>{exit.place}</span>
                {/if}
                {#if exit.problem}
                  <span class="stale">{sentence(exit.problem)} Reads through it fail.</span>
                {:else if exit.relays.length > 0}
                  <span class:caption={exit.place}>
                    {#each exit.relays as relay, i (relay)}
                      <span class="relay">{relay}{i < exit.relays.length - 1 ? ',' : ''}</span>{' '}
                    {/each}
                  </span>
                {/if}
              {/if}
              {#if exit.hosts.length > 0}
                {@render sites(exit.hosts)}
              {/if}
            </dd>
          {/each}
        </dl>
        {#if connection.exits_supported && browserAsks}
          <p class="caption">A task can also open a page through one of these by its name.</p>
        {/if}
      </div>
    {/if}

    {#if checkNow.unanswered}
      <Alert appearance="inline" variant="warn" role="status" class="wide">
        The daemon has not answered the request yet. Check that it is running.
      </Alert>
    {/if}
  {/if}
</ConnectionCard>

{#snippet sites(hosts: string[])}
  <ul class="hosts list-reset hstack wrap">
    {#each hosts as host (host)}
      <li class="code-chip">{host}</li>
    {/each}
  </ul>
{/snippet}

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

  .exit {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }

  .exits {
    row-gap: var(--space-3);
    margin-bottom: var(--space-1);
  }

  .relay {
    white-space: nowrap;
  }

  .hosts > li {
    overflow-wrap: anywhere;
  }

  .stale {
    font-size: var(--text-xs);
    color: var(--status-warn-fg);
  }
</style>
