<script lang="ts">
  import type { AdminPublicAddressConnection } from '$lib/api';
  import { Alert, Button, EmptyState, Timestamp } from '@minot/ui';
  import { Globe } from '@lucide/svelte';
  import CheckResult from './CheckResult.svelte';
  import ConnectionCard from './ConnectionCard.svelte';
  import { createConnectionCheck } from './connectionCheck.svelte';

  interface Props {
    connection: AdminPublicAddressConnection;
    /** Re-read `/admin/connections` once the daemon has answered a run. */
    onchecked: () => Promise<void> | void;
  }

  let { connection, onchecked }: Props = $props();

  const checkNow = createConnectionCheck(() => onchecked());

  const GUIDE = 'https://istota.cynium.com/docs/how-to/operate/reach-a-local-install-from-outside/';

  const BADGE = {
    off: { variant: 'neutral', label: 'Off' },
    unchecked: { variant: 'neutral', label: 'Not checked' },
    old: { variant: 'neutral', label: 'Not checked recently' },
    ok: { variant: 'success', label: 'Working' },
    warn: { variant: 'warn', label: 'Warning' },
    fail: { variant: 'danger', label: 'Failed' },
    skip: { variant: 'neutral', label: 'Not checked' },
  } as const;

  let check = $derived(connection.check);
  // Only a recent passing check says the name leads here; the settings do not.
  let standing = $derived.by((): keyof typeof BADGE => {
    if (connection.status === 'off') return 'off';
    if (check === null) return 'unchecked';
    if (check.status === 'ok' && check.stale) return 'old';
    return check.status;
  });
</script>

<ConnectionCard
  testid="public-address-card"
  title={connection.label}
  subtitle="Opens this install from outside this computer"
  icon={Globe}
  badge={BADGE[standing]}
  actions={connection.status === 'off' ? undefined : actions}
>
  {#if connection.status === 'off'}
    <div class="wide">
      <EmptyState actionLabel="Setup guide" actionHref={GUIDE}>
        Istota answers only on this computer, at {connection.local_address}. A public address lets
        your phone and other people reach it.
      </EmptyState>
    </div>
  {:else}
    <div class="panel" data-testid="public-address-check">
      <h3 class="micro-label">Last check</h3>
      <CheckResult
        {check}
        empty="Not checked yet. Check now runs the check at once."
        remedyTestid="public-address-remedy"
      />
      {#if check?.at}
        <p class="caption">checked <Timestamp value={check.at} format="relative" /></p>
      {/if}
      {#if check?.stale}
        <p class="stale">the daemon's last report is old</p>
      {/if}
    </div>

    <div class="panel">
      <h3 class="micro-label">Settings</h3>
      <dl class="kv">
        <dt>Address</dt>
        <dd>{connection.address}</dd>
        <dt>On this computer</dt>
        <dd>{connection.local_address}</dd>
        <dt>Through</dt>
        <dd>
          {connection.tunnel === 'cloudflare'
            ? 'Cloudflare tunnel, run by Istota'
            : 'Your own tunnel or proxy'}
        </dd>
        <dt>{connection.tunnel === 'cloudflare' ? 'Service URL' : 'Sends requests to'}</dt>
        <dd>{connection.service_url}</dd>
      </dl>
      {#if connection.tunnel === 'cloudflare'}
        <p class="caption">
          The Service URL is for the tunnel's settings at Cloudflare. A browser cannot open it.
        </p>
      {/if}
      <p class="caption">
        Change these in the Mac app's Settings, or with <code>istota-stack public-address</code>.
      </p>
    </div>

    {#if checkNow.unanswered}
      <Alert appearance="inline" variant="warn" role="status" class="wide">
        The daemon has not answered the request yet. Check that it is running.
      </Alert>
    {/if}
  {/if}
</ConnectionCard>

{#snippet actions()}
  <Button variant="secondary" href={GUIDE} target="_blank" rel="noopener noreferrer"
    >Setup guide</Button
  >
  <Button
    variant="secondary"
    onclick={checkNow.run}
    loading={checkNow.checking}
    loadingLabel="Checking…">Check now</Button
  >
{/snippet}

<style>
  .panel p {
    margin: 0;
  }

  .stale {
    font-size: var(--text-xs);
    color: var(--status-warn-fg);
  }
</style>
