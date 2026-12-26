<script lang="ts">
  import { base } from '$app/paths';
  import type { AdminVpnConnection } from '$lib/api';
  import { Alert, Button, EmptyState, Timestamp } from '@minot/ui';
  import { VPN_PARTS, VPN_PROVIDERS, VPN_WHEN_DOWN, vpnParts, vpnWays } from '$lib/vpn';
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

  /** The last check is on the card: a setup that cannot start and an outage are said instead. */
  let checked = $derived(connection.status === 'configured');

  let provider = $derived(VPN_PROVIDERS[connection.provider] ?? (connection.provider || 'Not set'));

  let unused = $derived(connection.uses.length === 0);
  let usedByAll = $derived(Object.keys(VPN_PARTS).every((part) => connection.uses.includes(part)));

  let ways = $derived(unused ? [] : vpnWays(connection));
  let exits = $derived(ways.some((way) => way.kind === 'named' || way.kind === 'unknown'));
  let listed = $derived(connection.all_sites || ways.some((way) => way.hosts.length > 0));
  // `browse --exit`: a page read through an exit that a task names.
  let browserAsks = $derived(
    connection.uses.includes('browser') && Object.keys(connection.exits).length > 0,
  );

  let missingKeys = $derived(connection.missing_keys.map((key) => `${key} key`).join(' and the '));

  /** Why an exit has no relay, unless the last check above says it already. */
  function noRelay(problem: string): string {
    if (checked && check?.detail.includes(problem)) return 'No server, so reads through it fail.';
    return `${problem.charAt(0).toUpperCase()}${problem.slice(1)}.`;
  }
</script>

<ConnectionCard
  testid="vpn-card"
  title={connection.label}
  subtitle="Reads websites from another address or country"
  icon={Waypoints}
  badge={BADGE[standing]}
  meta={checked && check?.at ? meta : undefined}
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
      </div>
    {/if}

    <div class="panel">
      <h3 class="micro-label">Settings</h3>
      <dl class="kv">
        <dt>Provider</dt>
        <dd>{provider}{connection.owned_only ? ', owned servers only' : ''}</dd>
        {#if !usedByAll}
          <dt>Used by</dt>
          <dd>{unused ? 'Nothing' : `${vpnParts(connection.uses)} only`}</dd>
        {/if}
        <dt>If it stays down</dt>
        <dd>{VPN_WHEN_DOWN[connection.when_down] ?? connection.when_down}</dd>
        {#if !connection.key_set}
          <dt>Private key</dt>
          <dd>{connection.key_set === null ? 'Unknown' : 'Not set'}</dd>
        {/if}
        {#if connection.missing_keys.includes('preshared')}
          <dt>Preshared key</dt>
          <dd>Not set</dd>
        {/if}
      </dl>
    </div>

    <div class="panel wide" data-testid="vpn-websites">
      <h3 class="micro-label">Websites</h3>
      {#if exits && !connection.exits_supported}
        <Alert appearance="inline" variant="warn">
          Named exits work with Mullvad only, so reads through the ones below fail.
        </Alert>
      {/if}
      {#if ways.length > 0}
        <dl class="ways">
          {#each ways as way (`${way.kind} ${way.name}`)}
            <dt>{way.name || 'no valid name'}</dt>
            <dd>{way.place || '–'}</dd>
            <dd class="reads">
              {#if way.kind === 'default' && connection.all_sites}
                <span>{ways.length > 1 ? 'All other websites' : 'All websites'}</span>
              {/if}
              {#if way.hosts.length > 0}
                <ul class="hosts list-reset hstack wrap">
                  {#each way.hosts as host (host)}
                    <li class="code-chip">{host}</li>
                  {/each}
                </ul>
              {:else if way.kind === 'named'}
                <span class="caption">
                  {browserAsks ? 'Only when a task names it' : 'No websites'}
                </span>
              {/if}
              {#if way.problem}
                <span class="stale">{noRelay(way.problem)}</span>
              {:else if way.kind === 'unknown'}
                <span class="stale">No exit has this name, so reads through it fail.</span>
              {/if}
            </dd>
          {/each}
        </dl>
      {/if}
      <p class="caption">
        {#if unused}
          Nothing uses the VPN, so every website is read directly.
        {:else if connection.all_sites}
          Subdomains are included.
        {:else if listed}
          Subdomains are included. Every other website is read directly.
        {:else if browserAsks}
          None are listed, so only a page that a task opens through an exit uses the VPN.
        {:else}
          None are listed, so nothing uses the VPN.
        {/if}
      </p>
    </div>

    {#if checkNow.unanswered}
      <Alert appearance="inline" variant="warn" role="status" class="wide">
        The daemon has not answered the request yet. Check that it is running.
      </Alert>
    {/if}
  {/if}
</ConnectionCard>

{#snippet meta()}
  <p class="caption">
    checked <Timestamp value={check?.at} format="relative" />{check?.stale
      ? ", and the daemon's last report is old"
      : ''}
  </p>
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

  /* A line for each exit: its name, its place and its websites. */
  .ways {
    display: grid;
    grid-template-columns: minmax(5rem, max-content) fit-content(18rem) minmax(0, 1fr);
    align-items: baseline;
    gap: var(--space-2) var(--space-4);
    margin: 0;
    font-size: var(--text-sm);
  }

  .ways > dt {
    color: var(--text-dim);
    overflow-wrap: anywhere;
  }

  .reads {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--space-1) var(--space-3);
  }

  @container settings (max-width: 40rem) {
    .ways {
      grid-template-columns: max-content minmax(0, 1fr);
      row-gap: var(--space-1);
    }

    .ways > .reads {
      grid-column: 2;
      margin-bottom: var(--space-2);
    }
  }

  .hosts > li {
    overflow-wrap: anywhere;
  }

  .stale {
    font-size: var(--text-xs);
    color: var(--status-warn-fg);
  }
</style>
