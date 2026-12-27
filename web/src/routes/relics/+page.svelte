<script lang="ts">
  /**
   * Relics: the pages Istota made for this user, and the devices that may open
   * each without signing in, and its public link. A relic opens at an address of the server's own,
   * outside the app's router, so its link is a full page load.
   */
  import { onDestroy, onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import { base } from '$app/paths';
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
  import ShareDialog from '$lib/components/relics/ShareDialog.svelte';
  import { getCurrentUser } from '$lib/userContext';
  import {
    Alert,
    AppShell,
    Button,
    Card,
    ConfirmDialog,
    EmptyState,
    KebabMenu,
    SettingsLayout,
    ShellHeader,
    Timestamp,
  } from '@minot/ui';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { latest } from '@minot/ui/ui/latest';
  import { onDocumentVisible } from '@minot/ui/ui/visibility';

  const LOAD_ERROR = 'Relics could not be loaded.';

  const identity = getCurrentUser();
  const botName = $derived(identity.user.bot_name);

  let data = $state<RelicList | null>(null);
  let loading = $state(true);
  let loadError = $state('');
  const adding = createConfirm<Relic>();
  const sharing = createConfirm<Relic>();
  const stopping = createConfirm<Relic>();
  const removing = createConfirm<Relic>();
  const removingDevice = createConfirm<{ relic: Relic; device: RelicDevice }>();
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
      loadError = '';
      loading = false;
    } catch (e) {
      if (!current()) return;
      if (e instanceof AuthError) return identity.expireSession();
      // Relics are switched off here, and then there is no such page.
      if (statusOf(e) === 404) return void goto(`${base}/`, { replaceState: true });
      if (!data) loadError = LOAD_ERROR;
      else if (!quiet) notifyError(LOAD_ERROR);
      loading = false;
    }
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
      if (e instanceof AuthError) return identity.expireSession();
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

  function askToStop(relic: Relic) {
    sharing.open = false;
    stopping.ask(relic);
  }

  async function confirmStop() {
    const relic = stopping.target;
    if (relic) await remove(() => unshareRelic(relic.id), 'No longer shared.');
  }

  function isFull(relic: Relic): boolean {
    return relic.devices.length >= (data?.max_devices ?? Infinity);
  }

  /** A path below the user's own folder, which they can find; not one on the server. */
  function ownPath(relic: Relic): string | null {
    return relic.source_path.startsWith('/') ? null : relic.source_path;
  }
</script>

<AppShell>
  {#snippet header()}
    <ShellHeader title="Relics" />
  {/snippet}

  <SettingsLayout
    description={data?.relics.length
      ? `Pages ${botName} made for you. Each one opens where you are signed in, and on the devices you add to it.`
      : undefined}
    {loading}
    {loadError}
    onRetry={retry}
  >
    {#if data && data.relics.length === 0}
      <EmptyState title="No relics yet">
        Relics are things {botName} makes for you: pages, documents, dashboards, small apps. Ask for one
        in chat, and it shows up here.
      </EmptyState>
    {:else if data}
      {#each data.relics as relic (relic.id)}
        {@const path = ownPath(relic)}
        <Card as="article" aria-label={relic.title}>
          <div class="relic-row relic-head">
            <div class="relic-text">
              <h2 class="title-section">
                {#if relic.missing}
                  {relic.title}
                {:else}
                  <a class="link-quiet" href={relic.address} data-sveltekit-reload>{relic.title}</a>
                {/if}
              </h2>
              <span class="caption">
                Saved <Timestamp value={relic.saved_at} format="relative" />
              </span>
            </div>
            <div class="hstack relic-actions">
              {#if !relic.missing}
                <Button
                  variant="secondary"
                  size="sm"
                  ariaLabel="Share {relic.title}"
                  onclick={() => sharing.ask(relic)}>Share</Button
                >
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={isFull(relic)}
                  ariaLabel="Add a device to {relic.title}"
                  onclick={() => adding.ask(relic)}>Add a device</Button
                >
              {/if}
              <KebabMenu
                ariaLabel="Actions for {relic.title}"
                items={[{ label: 'Remove', danger: true, onSelect: () => removing.ask(relic) }]}
              />
            </div>
          </div>

          {#if relic.missing}
            <Alert appearance="inline">
              The page’s file is missing, so it does not open. Ask {botName} to save it again.
              {#if path}It was made from <code>{path}</code>.{/if}
              What was saved in it and its devices are kept.
            </Alert>
          {/if}

          {#if relic.share}
            {@const { share } = relic}
            <div class="relic-part">
              <h3>Shared</h3>
              <ul class="divided-list">
                <li class="relic-row">
                  <div class="relic-text">
                    <span>Anyone with the link</span>
                    <span class="caption">
                      {share.follows ? 'This and later versions' : 'One version'} · until
                      <Timestamp value={share.expires_at} empty="you stop it" />
                    </span>
                  </div>
                  <Button
                    variant="secondary"
                    size="sm"
                    ariaLabel="Stop sharing {relic.title}"
                    onclick={() => stopping.ask(relic)}>Stop</Button
                  >
                </li>
              </ul>
              {#if share.missing && !relic.missing}
                <Alert appearance="inline">
                  The shared copy is missing, so the link opens nothing. Share it again to bring the
                  link back.
                </Alert>
              {:else if share.older && !relic.missing}
                <p class="caption">
                  The shared version is older than yours. Share it again to put the new one behind
                  the same link.
                </p>
              {/if}
            </div>
          {/if}

          {#if relic.devices.length > 0}
            <div class="relic-part">
              <h3>Devices</h3>
              <ul class="divided-list">
                {#each relic.devices as device (device.id)}
                  <li class="relic-row">
                    <div class="relic-text">
                      <span>{device.label}</span>
                      <span class="caption">
                        Added <Timestamp value={device.added_at} /> · last used
                        <Timestamp value={device.last_used_at} format="relative" empty="never" />
                      </span>
                    </div>
                    <Button
                      variant="secondary"
                      size="sm"
                      ariaLabel="Remove {device.label} from {relic.title}"
                      onclick={() => removingDevice.ask({ relic, device })}>Remove</Button
                    >
                  </li>
                {/each}
              </ul>
              {#if isFull(relic)}
                <p class="caption">
                  A relic opens on {data.max_devices} devices at most. Remove one to add another.
                </p>
              {/if}
            </div>
          {/if}
        </Card>
      {/each}
    {/if}
  </SettingsLayout>
</AppShell>

<AddDeviceDialog
  bind:open={adding.open}
  relic={adding.target}
  onChanged={() => refresh({ quiet: true })}
  onAuthLost={() => identity.expireSession()}
/>

<ShareDialog
  bind:open={sharing.open}
  relic={sharing.target}
  {botName}
  onChanged={() => refresh({ quiet: true })}
  onStop={askToStop}
  onAuthLost={() => identity.expireSession()}
/>

<ConfirmDialog
  bind:open={stopping.open}
  title="Stop sharing"
  message={stopping.target
    ? `Stop sharing ${stopping.target.title}? Its link stops working for everyone who has it, for good. Sharing again makes a new one.`
    : ''}
  confirmLabel="Stop sharing"
  busyLabel="Stopping…"
  confirmVariant="danger"
  onConfirm={confirmStop}
/>

<ConfirmDialog
  bind:open={removing.open}
  title="Remove relic"
  message={removing.target
    ? `Remove ${removing.target.title}? The page is deleted with everything saved in it, and its devices and its public link no longer open it. This cannot be undone.`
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
  .relic-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-3);
  }

  .relic-text {
    display: flex;
    flex-direction: column;
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .relic-actions {
    flex-shrink: 0;
  }

  /* A title too long for one line takes the row, and the buttons go under it. */
  @media (max-width: 640px) {
    .relic-head {
      flex-wrap: wrap;
      row-gap: var(--space-2);
    }
  }

  /* The card's own padding ends the list. */
  .relic-part li:last-child {
    padding-bottom: 0;
  }

  .relic-part > :global(.banner),
  .relic-part > .caption {
    margin-top: var(--space-2);
  }
</style>
