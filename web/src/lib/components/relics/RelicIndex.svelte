<script lang="ts">
  /**
   * The Relics index of the Files page: the pages Istota made for this user, and
   * from each row who it is shared with, the devices that open it, and its removal.
   * Below them are the ones other people shared with this user, which can only be
   * opened. A relic opens at an address of the server's own, outside the app's
   * router, so its link is a full page load.
   */
  import { onDestroy, onMount } from 'svelte';
  import { AppWindow } from '@lucide/svelte';
  import {
    AuthError,
    getRelics,
    removeRelic,
    removeRelicDevice,
    unshareRelic,
    type Relic,
    type RelicDevice,
    type RelicList,
  } from '$lib/api';
  import AddDeviceDialog from '$lib/components/relics/AddDeviceDialog.svelte';
  import DevicesDialog from '$lib/components/relics/DevicesDialog.svelte';
  import ShareDialog from '$lib/components/relics/ShareDialog.svelte';
  import { whoGets } from '$lib/components/relics/audience';
  import IndexCaption from '$lib/components/workspace/IndexCaption.svelte';
  import IndexRow from '$lib/components/workspace/IndexRow.svelte';
  import {
    Badge,
    ConfirmDialog,
    EmptyState,
    KebabMenu,
    LoadState,
    Timestamp,
    type KebabItem,
  } from '@minot/ui';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { latest } from '@minot/ui/ui/latest';
  import { onDocumentVisible } from '@minot/ui/ui/visibility';

  let {
    label,
    botName,
    revealSource,
    onAuthLost,
  }: {
    label: string;
    botName: string;
    /** The menu entry that shows the file a relic was made from, given its path in My files. */
    revealSource: (path: string) => KebabItem;
    onAuthLost: () => void;
  } = $props();

  const uid = $props.id();
  const LOAD_ERROR = 'Relics could not be loaded.';

  let data = $state<RelicList | null>(null);
  let off = $state(false);
  let loading = $state(true);
  let loadError = $state('');
  const adding = createConfirm<Relic>();
  const sharing = createConfirm<Relic>();
  const stopping = createConfirm<Relic>();
  const removing = createConfirm<Relic>();
  const removingDevice = createConfirm<{ relic: Relic; device: RelicDevice }>();
  let devicesOpen = $state(false);
  let devicesOf = $state('');
  // Read off the list, so the dialog follows a removal.
  const withDevices = $derived(data?.relics.find((relic) => relic.id === devicesOf) ?? null);
  const shared = $derived(data?.shared_with_you ?? []);
  const loads = latest();
  onDestroy(() => loads.dispose());

  function statusOf(e: unknown): number | undefined {
    return (e as { status?: number }).status;
  }

  /** `quiet` is a read nobody asked for, which says nothing when it fails. */
  async function refresh({ quiet = false } = {}) {
    const current = loads.next();
    try {
      const list = await getRelics();
      if (!current()) return;
      data = list;
      off = false;
      loadError = '';
    } catch (e) {
      if (!current()) return;
      if (e instanceof AuthError) return onAuthLost();
      if (statusOf(e) === 404) off = true;
      else if (!data) loadError = LOAD_ERROR;
      else if (!quiet) notifyError(LOAD_ERROR);
    }
    loading = false;
  }

  function retry() {
    loading = true;
    loadError = '';
    void refresh();
  }

  onMount(() => {
    void refresh();
    // A device is added on that device, so the list may have changed meanwhile.
    return onDocumentVisible(() => void refresh({ quiet: true }));
  });

  /** Runs a removal; one that was made already elsewhere counts as done. */
  async function remove(work: () => Promise<void>, done: string) {
    try {
      await work();
    } catch (e) {
      if (e instanceof AuthError) return onAuthLost();
      if (statusOf(e) !== 404) throw e;
    }
    notifySuccess(done);
    await refresh();
  }

  async function confirmRemove() {
    const relic = removing.target;
    if (relic) await remove(() => removeRelic(relic.id), 'Relic removed.');
  }

  async function confirmRemoveDevice() {
    const target = removingDevice.target;
    if (!target) return;
    const { relic, device } = target;
    await remove(() => removeRelicDevice(relic.id, device.id), 'Device removed.');
  }

  async function confirmStop() {
    const relic = stopping.target;
    if (relic) await remove(() => unshareRelic(relic.id), 'No longer shared.');
  }

  function stopMessage({ title, share }: Relic): string {
    const link =
      'link stops working for everyone who has it, for good. Sharing again makes a new one.';
    const readers = 'The people and groups it is shared with can no longer open it';
    if (!share?.readers.length) return `Stop sharing ${title}? Its ${link}`;
    return `Stop sharing ${title}? ${readers}${share.by_link ? `, and its ${link}` : '.'}`;
  }

  function askToStop(relic: Relic) {
    sharing.open = false;
    stopping.ask(relic);
  }

  function showDevices(relic: Relic) {
    devicesOf = relic.id;
    devicesOpen = true;
  }

  function addDevice(relic: Relic) {
    devicesOpen = false;
    adding.ask(relic);
  }

  /** A path below the user's own folder, which they can find; not one on the server. */
  function ownPath(relic: Relic): string | null {
    return relic.source_path.startsWith('/') ? null : relic.source_path;
  }

  function open(address: string): KebabItem {
    return { label: 'Open', href: address, reload: true };
  }

  function actions(relic: Relic): KebabItem[] {
    const path = ownPath(relic);
    return [
      ...(relic.missing
        ? []
        : [open(relic.address), { label: 'Share', onSelect: () => sharing.ask(relic) }]),
      ...(relic.share ? [{ label: 'Stop sharing', onSelect: () => stopping.ask(relic) }] : []),
      { label: 'Devices', onSelect: () => showDevices(relic) },
      ...(path ? [{ ...revealSource(path), label: 'Reveal source file' }] : []),
      { label: 'Remove', danger: true, onSelect: () => removing.ask(relic) },
    ];
  }
</script>

{#snippet link(title: string, address: string)}
  <a class="index-name" href={address} data-sveltekit-reload>{title}</a>
{/snippet}

<section class="index relic-index" aria-label={label}>
  <LoadState {loading} error={loadError} onRetry={retry} loadingLabel="Loading relics…">
    {#if off}
      <EmptyState>Relics are switched off on this server.</EmptyState>
    {:else if data && data.relics.length === 0}
      <EmptyState title={shared.length ? 'No relics of your own yet' : 'No relics yet'}>
        Relics are things {botName} makes for you: pages, documents, dashboards, small apps. Ask for one
        in chat, and it shows up here.
      </EmptyState>
    {:else if data}
      <IndexCaption
        caption="Pages {botName} made for you. Each one opens where you are signed in, and on the devices you add to it."
      />
      <ul class="list-reset">
        {#each data.relics as relic (relic.id)}
          {@const path = ownPath(relic)}
          {#snippet state()}
            {#if relic.missing}
              <Badge size="sm" variant="warn">File missing</Badge>
            {/if}
            {#if relic.share?.missing}
              <Badge size="sm" variant="warn">Shared copy missing</Badge>
            {:else if relic.share?.older}
              <Badge size="sm" variant="warn">Older version shared</Badge>
            {:else if relic.share}
              <Badge size="sm" variant="info">Shared</Badge>
            {/if}
          {/snippet}
          <IndexRow
            aria-label={relic.title}
            icon={AppWindow}
            badges={relic.missing || relic.share ? state : undefined}
          >
            {#snippet name()}
              {#if relic.missing}
                <span class="index-name">{relic.title}</span>
              {:else}
                {@render link(relic.title, relic.address)}
              {/if}
            {/snippet}
            <span class="caption">
              Saved <Timestamp value={relic.saved_at} format="relative" />
              {#if relic.devices.length}
                · {relic.devices.length}
                {relic.devices.length === 1 ? 'device' : 'devices'}
              {/if}
            </span>
            {#if relic.share}
              {@const gets = whoGets(relic.share)}
              <span class="caption">
                {#if gets}
                  {gets}
                  {relic.share.follows ? 'this and later versions' : 'one version'}, until
                  <Timestamp value={relic.share.expires_at} empty="you stop it" />
                {:else}
                  Nobody it is shared with can open it now.
                {/if}
              </span>
            {/if}
            {#if relic.missing}
              <span class="caption lead">
                It does not open. Ask {botName} to save it again.
                {#if path}It was made from {path}.{/if}
                What was saved in it and its devices are kept.
              </span>
            {:else if relic.share?.missing}
              <span class="caption lead">
                The shared copy is missing, so it opens for nobody you shared it with. Share it
                again to bring it back.
              </span>
            {:else if relic.share?.older}
              <span class="caption lead">
                The shared version is older than yours. Open Share to give others the new one.
              </span>
            {/if}
            {#snippet trailing()}
              <KebabMenu ariaLabel="Actions for {relic.title}" items={actions(relic)} />
            {/snippet}
          </IndexRow>
        {/each}
      </ul>
    {/if}
    {#if !off && shared.length}
      <h2 class="micro-label shared-title" id="{uid}-shared">Shared with you</h2>
      <ul class="list-reset" aria-labelledby="{uid}-shared">
        {#each shared as relic (relic.id)}
          <IndexRow aria-label={relic.title} icon={AppWindow}>
            {#snippet name()}{@render link(relic.title, relic.address)}{/snippet}
            <span class="caption">
              Shared by {relic.owner.display_name}, until
              <Timestamp value={relic.expires_at} empty="they stop it" />
            </span>
            {#snippet trailing()}
              <KebabMenu ariaLabel="Actions for {relic.title}" items={[open(relic.address)]} />
            {/snippet}
          </IndexRow>
        {/each}
      </ul>
    {/if}
  </LoadState>
</section>

<DevicesDialog
  bind:open={devicesOpen}
  relic={withDevices}
  max={data?.max_devices ?? Infinity}
  onAdd={addDevice}
  onRemove={(relic, device) => removingDevice.ask({ relic, device })}
/>

<AddDeviceDialog
  bind:open={adding.open}
  relic={adding.target}
  onChanged={() => refresh({ quiet: true })}
  {onAuthLost}
/>

<ShareDialog
  bind:open={sharing.open}
  relic={sharing.target}
  {botName}
  onChanged={() => refresh({ quiet: true })}
  onStop={askToStop}
  {onAuthLost}
/>

<ConfirmDialog
  bind:open={stopping.open}
  title="Stop sharing"
  message={stopping.target ? stopMessage(stopping.target) : ''}
  confirmLabel="Stop sharing"
  busyLabel="Stopping…"
  confirmVariant="danger"
  onConfirm={confirmStop}
/>

<ConfirmDialog
  bind:open={removing.open}
  title="Remove relic"
  message={removing.target
    ? `Remove ${removing.target.title}? The page is deleted with everything saved in it, and its devices and everybody it is shared with can no longer open it. This cannot be undone.`
    : ''}
  confirmLabel="Remove"
  busyLabel="Removing…"
  confirmVariant="danger"
  onConfirm={confirmRemove}
/>

<ConfirmDialog
  bind:open={removingDevice.open}
  title="Remove device"
  message={removingDevice.target
    ? `Remove ${removingDevice.target.device.label}? It can no longer open ${removingDevice.target.relic.title}, from now on. What was saved in the page stays.`
    : ''}
  confirmLabel="Remove"
  busyLabel="Removing…"
  confirmVariant="danger"
  onConfirm={confirmRemoveDevice}
/>

<style>
  .relic-index {
    display: flex;
    flex-direction: column;
    min-height: 0;
    overflow-y: auto;
  }
  .shared-title {
    padding: var(--space-4) var(--space-3) var(--space-2);
  }
</style>
