<script lang="ts" module>
  /** Between reads of the relic's devices, each awaited. */
  export const POLL_MS = 3_000;
</script>

<script lang="ts">
  /**
   * Relics → Add a device: a one-use link that lets another browser open one
   * relic, as a QR code and as text to copy.
   *
   * Opening makes the link. The dialog then reads the relic's devices until one
   * that was not there before turns up, or the countdown ends. The link gives
   * access, so it is held here alone and dropped on close. It is not withdrawn
   * then: it may have been copied to somebody, and it expires by itself.
   */
  import { onDestroy, untrack } from 'svelte';
  import { AuthError, createRelicDeviceLink, getRelics, type Relic } from '$lib/api';
  import type { RelicDeviceLink } from '$lib/api';
  import { Alert, Button, CopyField, Modal } from '@minot/ui';
  import QrCode from '$lib/components/QrCode.svelte';
  import { pause } from '$lib/doctorRun';

  interface Props {
    open: boolean;
    relic: Relic | null;
    /** The relic's devices, or the relic itself, are not what the page shows. */
    onChanged: () => void | Promise<void>;
    /** A request answered 401: the page ends the session. */
    onAuthLost: () => void;
  }

  let { open = $bindable(), relic, onChanged, onAuthLost }: Props = $props();

  type View =
    | { kind: 'idle' }
    | { kind: 'making' }
    | { kind: 'failed'; message: string }
    | { kind: 'link'; link: RelicDeviceLink }
    | { kind: 'expired' }
    | { kind: 'added'; label: string };

  let view: View = $state({ kind: 'idle' });
  let remaining = $state(0);
  let run: AbortController | null = null;

  const countdown = $derived(
    `${Math.floor(remaining / 60)}:${String(remaining % 60).padStart(2, '0')}`,
  );

  async function start() {
    run?.abort();
    if (!relic) return;
    const { id } = relic;
    const { signal } = (run = new AbortController());
    view = { kind: 'making' };
    let link: RelicDeviceLink;
    try {
      link = await createRelicDeviceLink(id);
    } catch (e) {
      if (signal.aborted) return;
      if (e instanceof AuthError) return onAuthLost();
      const { status } = e as { status?: number };
      view = {
        kind: 'failed',
        message:
          status === 404
            ? 'This relic no longer exists.'
            : status === 409
              ? (e as Error).message
              : "Couldn't make a link.",
      };
      if (status === 404 || status === 409) void onChanged();
      return;
    }
    if (signal.aborted) return;
    const deadline = Date.now() + link.expires_in * 1000;
    view = { kind: 'link', link };
    void countDown(deadline, signal);
    void follow(id, link, deadline, signal);
  }

  async function countDown(deadline: number, signal: AbortSignal) {
    while (!signal.aborted) {
      remaining = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
      if (remaining === 0) return;
      await pause(1000, signal);
    }
  }

  /** Reads until a device is added, and once more at the end before calling the link expired. */
  async function follow(id: string, link: RelicDeviceLink, deadline: number, signal: AbortSignal) {
    const known = new Set(link.devices.map((device) => device.id));
    for (let last = false; !last;) {
      const left = deadline - Date.now();
      last = left <= POLL_MS;
      await pause(Math.min(POLL_MS, Math.max(0, left)), signal);
      if (signal.aborted) return;
      try {
        const { relics } = await getRelics();
        if (signal.aborted) return;
        const added = relics
          .find((listed) => listed.id === id)
          ?.devices.find((device) => !known.has(device.id));
        if (added) {
          run?.abort();
          view = { kind: 'added', label: added.label };
          void onChanged();
          return;
        }
      } catch (e) {
        if (signal.aborted) return;
        if (e instanceof AuthError) return onAuthLost();
        // The link works whether or not this read did.
      }
    }
    run?.abort();
    view = { kind: 'expired' };
  }

  function stop() {
    run?.abort();
    run = null;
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

  onDestroy(stop);
</script>

<Modal bind:open title="Add a device" description={relic?.title} width="26rem">
  {#if view.kind === 'making'}
    <p class="caption">Making a link…</p>
  {:else if view.kind === 'failed'}
    <Alert appearance="inline" variant="danger" role="alert">
      {view.message}
      {#snippet actions()}
        <Button variant="secondary" size="sm" onclick={start}>Try again</Button>
      {/snippet}
    </Alert>
  {:else if view.kind === 'expired'}
    <div class="add-device">
      <p>This link has expired.</p>
      <Button variant="primary" class="renew" onclick={start}>Make a new link</Button>
    </div>
  {:else if view.kind === 'added'}
    <p class="added" role="status">{view.label} can now open this relic without signing in.</p>
  {:else if view.kind === 'link'}
    <div class="add-device">
      <div class="code">
        <QrCode value={view.link.address} label="QR code of the link" />
      </div>
      <p class="description">
        Scan this with the other device and tap Open on this device. Or send it the link.
      </p>
      <CopyField label="Link" value={view.link.address} monospace />
      <p class="description num">Works once. Expires in {countdown}</p>
      {#if view.link.this_computer_only}
        <Alert appearance="inline" variant="warn">
          This server has no public address, so the link opens on this computer only.
        </Alert>
      {/if}
      <p class="caption">
        Whoever opens the link first gets this relic, so send it only to the person it is for.
      </p>
      <p class="caption">
        A browser signed in here as someone else is refused. Open the link in a private window
        there.
      </p>
    </div>
  {/if}

  {#snippet footer()}
    {#if view.kind === 'added'}
      <Button variant="primary" onclick={() => (open = false)}>Done</Button>
    {:else}
      <Button variant="secondary" onclick={() => (open = false)}>Close</Button>
    {/if}
  {/snippet}
</Modal>

<style>
  .add-device {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }

  .add-device p,
  .added {
    margin: 0;
  }

  .added {
    overflow-wrap: anywhere;
  }

  .add-device :global(.renew) {
    align-self: flex-start;
  }

  .code {
    display: flex;
    justify-content: center;
  }
</style>
