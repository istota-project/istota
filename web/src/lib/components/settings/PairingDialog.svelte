<script lang="ts" module>
  /** Between status reads, each awaited. */
  export const POLL_MS = 2_000;
  /** Past this the dialog stops asking: a code lives five minutes. */
  export const POLL_LIMIT_MS = 360_000;
  /** Failed reads in a row before the dialog says it lost contact. */
  export const MAX_POLL_FAILURES = 3;
</script>

<script lang="ts">
  /**
   * A QR sign-in code for the Istota iPhone app (docs/reference/mobile-pairing-v1.md).
   *
   * Opening mints a code; the dialog then follows it with a bounded loop of
   * awaited status reads until the phone is connected, the code expires or is
   * cancelled, or `POLL_LIMIT_MS` passes. The countdown is the dialog's own,
   * from the `expires_in` the mint returned, so it expires without waiting for
   * the server. Closing while nobody has scanned the code withdraws it,
   * fire-and-forget, since it expires anyway.
   */
  import { onDestroy, untrack } from 'svelte';
  import {
    AuthError,
    cancelMobilePairing,
    createMobilePairing,
    getMobilePairing,
    PairingLimitError,
    PairingUnavailableError,
    type MobilePairing,
    type PairingStatus,
  } from '$lib/api';
  import { Alert, Button, CopyField, Modal } from '@minot/ui';
  import QrCode from '$lib/components/QrCode.svelte';
  import { pause } from '$lib/doctorRun';

  interface Props {
    open: boolean;
    /** Called once when the phone is signed in, to reload the device list. */
    onChanged: () => void | Promise<void>;
    /** A read answered 401: the page ends the session. */
    onAuthLost: () => void;
  }

  let { open = $bindable(), onChanged, onAuthLost }: Props = $props();

  type View =
    | { kind: 'idle' }
    | { kind: 'minting' }
    | { kind: 'failed'; message: string }
    | { kind: 'code'; pairing: MobilePairing; status: PairingStatus; lost: boolean };

  let view: View = $state({ kind: 'idle' });
  let now = $state(Date.now());
  let deadline = 0;
  let run: AbortController | null = null;
  let ticker: ReturnType<typeof setInterval> | null = null;

  const remaining = $derived(Math.max(0, Math.ceil((deadline - now) / 1000)));
  const countdown = $derived(
    `${Math.floor(remaining / 60)}:${String(remaining % 60).padStart(2, '0')}`,
  );

  function stopTicker() {
    if (ticker) clearInterval(ticker);
    ticker = null;
  }

  function halt() {
    run?.abort();
    run = null;
    stopTicker();
  }

  function mintFailure(e: unknown): string {
    if (e instanceof PairingUnavailableError) {
      return "This server isn't set up for the app. It needs a public HTTPS address.";
    }
    if (e instanceof PairingLimitError) {
      return 'You already have three codes open. Close one or wait five minutes.';
    }
    return "Couldn't create a code.";
  }

  async function start() {
    halt();
    const current = new AbortController();
    run = current;
    view = { kind: 'minting' };
    let pairing: MobilePairing;
    try {
      pairing = await createMobilePairing();
    } catch (e) {
      if (current.signal.aborted) return;
      if (e instanceof AuthError) {
        onAuthLost();
        return;
      }
      view = { kind: 'failed', message: mintFailure(e) };
      return;
    }
    if (current.signal.aborted) {
      // Closed while the mint was in flight: nobody will see this code.
      void cancelMobilePairing(pairing.id).catch(() => {});
      return;
    }
    deadline = Date.now() + pairing.expires_in * 1000;
    now = Date.now();
    view = { kind: 'code', pairing, status: 'pending', lost: false };
    ticker = setInterval(tick, 1000);
    void follow(pairing.id, current.signal);
  }

  function tick() {
    now = Date.now();
    if (view.kind === 'code' && view.status === 'pending' && now >= deadline) {
      stopTicker();
      void lastLook(view.pairing.id, run?.signal);
    }
  }

  /** A phone may have spent the code since the last poll; ask once before calling it expired. */
  async function lastLook(id: number, signal: AbortSignal | undefined) {
    let status: PairingStatus = 'expired';
    try {
      ({ status } = await getMobilePairing(id, signal));
    } catch {
      // The countdown has already answered.
    }
    if (signal?.aborted) return;
    settle(status === 'pending' ? 'expired' : status);
  }

  function settle(status: PairingStatus) {
    if (view.kind !== 'code' || view.status === status) return;
    view = { ...view, status };
    if (status === 'pending') return;
    stopTicker();
    if (status === 'signing_in') return;
    run?.abort();
    run = null;
    if (status === 'connected') void onChanged();
  }

  async function follow(id: number, signal: AbortSignal) {
    const until = Date.now() + POLL_LIMIT_MS;
    let failures = 0;
    while (Date.now() < until) {
      await pause(POLL_MS, signal);
      if (signal.aborted) return;
      let status: PairingStatus;
      try {
        ({ status } = await getMobilePairing(id, signal));
      } catch (e) {
        if (signal.aborted) return;
        if (e instanceof AuthError) {
          onAuthLost();
          return;
        }
        failures += 1;
        if (failures >= MAX_POLL_FAILURES) {
          if (view.kind === 'code') view = { ...view, lost: true };
          return;
        }
        continue;
      }
      if (signal.aborted) return;
      failures = 0;
      settle(status);
      if (status !== 'pending' && status !== 'signing_in') return;
    }
    // A sign-in still unfinished this long after the scan is not coming.
    if (!signal.aborted) settle('expired');
  }

  function stop() {
    const shown = view;
    halt();
    if (shown.kind === 'code' && shown.status === 'pending') {
      void cancelMobilePairing(shown.pairing.id).catch(() => {});
    }
    view = { kind: 'idle' };
  }

  let wasOpen = false;
  $effect(() => {
    const isOpen = open;
    untrack(() => {
      if (isOpen && !wasOpen) void start();
      else if (!isOpen && wasOpen) stop();
      wasOpen = isOpen;
    });
  });

  onDestroy(() => {
    if (wasOpen) stop();
  });
</script>

{#snippet lostNotice()}
  <Alert appearance="inline" variant="warn" role="alert">
    Lost contact with the server. This page can't tell whether your phone signed in.
  </Alert>
{/snippet}

<Modal bind:open title="Sign in on your phone" width="26rem">
  {#if view.kind === 'minting'}
    <p class="caption">Creating a code…</p>
  {:else if view.kind === 'failed'}
    <Alert appearance="inline" variant="danger" role="alert">
      {view.message}
      {#snippet actions()}
        <Button variant="secondary" size="sm" onclick={start}>Try again</Button>
      {/snippet}
    </Alert>
  {:else if view.kind === 'code'}
    {#if view.status === 'expired' || view.status === 'cancelled'}
      <div class="pairing">
        <p>This code has expired.</p>
        <Button variant="primary" class="renew" onclick={start}>Show a new code</Button>
      </div>
    {:else if view.status === 'pending'}
      <div class="pairing">
        <div class="code">
          <QrCode value={view.pairing.payload} label="Sign-in code" />
        </div>
        <p class="description">On your phone, open the Istota app and tap Scan QR code.</p>
        <CopyField label="Server address" value={view.pairing.server} monospace />
        <p class="countdown num">Expires in {countdown}</p>
        {#if view.lost}{@render lostNotice()}{/if}
        <p class="caption">
          Anyone who scans this code can sign in as you. Show it only to your own phone.
        </p>
      </div>
    {:else}
      <div class="pairing">
        <p role="status">
          {view.status === 'signing_in' ? 'Your phone is signing in…' : 'Your phone is signed in.'}
        </p>
        {#if view.lost}{@render lostNotice()}{/if}
      </div>
    {/if}
  {/if}

  {#snippet footer()}
    {#if view.kind === 'code' && view.status === 'connected'}
      <Button variant="primary" onclick={() => (open = false)}>Done</Button>
    {:else}
      <Button variant="secondary" onclick={() => (open = false)}>Close</Button>
    {/if}
  {/snippet}
</Modal>

<style>
  .pairing {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }

  .pairing p {
    margin: 0;
  }

  .pairing :global(.renew) {
    align-self: flex-start;
  }

  .code {
    display: flex;
    justify-content: center;
  }

  .countdown {
    font-size: var(--text-sm);
    color: var(--text-muted);
  }
</style>
