<script lang="ts">
  import { onMount } from 'svelte';
  import { onDocumentVisible } from '@minot/ui/ui/visibility';
  import {
    AuthError,
    listPushDevices,
    deletePushDevice,
    type PushDevice,
    listPushCategories,
    type PushCategory,
  } from '$lib/api';
  import { Alert, Button, EmptyState, LoadState, Select, Card, Field, Checkbox } from '@minot/ui';
  import { getUserSettings } from '$lib/settings/userSettingsContext';
  import { isManaged, managedBadge } from '$lib/settings/managed';
  import { getCurrentUser } from '$lib/userContext';
  import { pushAvailable } from '$lib/platform/nativePush';
  import { deviceModel } from '$lib/platform/native';
  import { syncEnrollment, type EnrollmentSync } from '$lib/platform/pushEnrollment';
  // The location plugin already opens this app's system Settings page.
  import { openAppSettings } from '$lib/platform/nativeLocation';
  import { invalidateNotificationCounts } from '$lib/stores/notifications';

  const settings = getUserSettings();
  const identity = getCurrentUser();
  const profile = $derived(settings.profile);
  let devices: PushDevice[] = $state([]);
  const contentLabels: Record<PushDevice['content'], string> = {
    encrypted: 'Private previews',
    generic: 'Private, no preview',
    legacy: 'Standard previews',
  };
  const anyPrivate = $derived(devices.some((device) => device.content !== 'legacy'));
  const anyStandard = $derived(devices.some((device) => device.content === 'legacy'));
  let loading = $state(true);
  let error = $state('');
  let removing: number | null = $state(null);
  let categories: PushCategory[] = $state([]);
  let categoriesLoading = $state(true);
  let categoriesError = $state('');
  let native = $state(false);
  const model = deviceModel();
  let sync = $state<EnrollmentSync | null>(null);
  let syncing = $state(false);
  const thisDeviceId = $derived(sync?.state === 'registered' ? sync.deviceId : null);
  const otherDevices = $derived(devices.some((device) => device.id !== thisDeviceId));

  // The iOS permission is the only switch: the layout registers this device on load, and
  // this repeats it so the card shows the result, and after a denial on return from iOS Settings.
  async function runSync() {
    if (syncing) return;
    syncing = true;
    try {
      sync = await syncEnrollment({ ask: true });
      if (sync.state === 'signed_out') identity.expireSession();
      if (sync.state === 'registered') {
        invalidateNotificationCounts();
        await loadDevices();
      }
    } finally {
      syncing = false;
    }
  }

  async function openSettings() {
    try {
      await openAppSettings();
    } catch {
      error = 'Could not open iOS Settings.';
    }
  }
  const chatOptions = [
    { value: 'alerts', label: 'Alerts and badge' },
    { value: 'badge', label: 'Badge only' },
    { value: 'off', label: 'Off' },
  ];

  async function loadCategories() {
    categoriesLoading = true;
    categoriesError = '';
    try {
      categories = (await listPushCategories()).categories;
    } catch (e) {
      if (e instanceof AuthError) identity.expireSession();
      else categoriesError = (e as Error).message || 'Could not load notification categories.';
    } finally {
      categoriesLoading = false;
    }
  }

  async function loadDevices() {
    try {
      devices = (await listPushDevices()).devices;
    } catch (e) {
      if (e instanceof AuthError) identity.expireSession();
      else error = (e as Error).message || 'Could not load devices.';
    } finally {
      loading = false;
    }
  }

  async function removeDevice(id: number) {
    removing = id;
    error = '';
    try {
      await deletePushDevice(id);
      devices = devices.filter((device) => device.id !== id);
    } catch (e) {
      if (e instanceof AuthError) identity.expireSession();
      else error = (e as Error).message || 'Could not remove the device.';
    } finally {
      removing = null;
    }
  }

  onMount(() => {
    native = pushAvailable();
    void loadDevices();
    void loadCategories();
    if (!native) return;
    void runSync();
    return onDocumentVisible(() => {
      if (sync?.state === 'not_allowed') void runSync();
    });
  });
</script>

<Card
  title="Inbox notifications"
  description="Enabled categories send alerts and count toward the app badge. These choices do not change your inbox, its bell count or delivery to email and Talk."
>
  <LoadState
    scope="card"
    loading={categoriesLoading}
    loadingLabel="Loading categories…"
    error={categoriesError}
    onRetry={loadCategories}
    retryLabel="Retry categories"
  >
    {#if profile}
      {#each categories as category (category.id)}
        <Field
          label={category.label}
          checkbox
          badge={managedBadge(profile, 'push_inbox_categories')}
        >
          <Checkbox
            checked={profile.push_inbox_categories?.[category.id] ?? true}
            disabled={isManaged(profile, 'push_inbox_categories')}
            onchange={(on) => {
              if (profile) {
                profile.push_inbox_categories = {
                  ...profile.push_inbox_categories,
                  [category.id]: on,
                };
              }
            }}
          />
        </Field>
      {/each}
    {/if}
  </LoadState>
</Card>

<Card
  title="Push notifications"
  description="Every iPhone and iPad signed in to the Istota app gets notifications, unless they are turned off for the app in its iOS Settings."
>
  {#if native}
    {#if sync?.state === 'not_allowed'}
      <p class="description">
        Notifications are off for Istota in iOS Settings. Turn them on there and this {model} is registered
        when you come back.
      </p>
      <Button variant="secondary" size="sm" onclick={openSettings}>Open iOS Settings</Button>
    {:else if sync?.state === 'failed'}
      <Alert appearance="inline" variant="danger" role="alert"
        >Could not register this {model} for notifications: {sync.message}</Alert
      >
      <Button
        variant="secondary"
        size="sm"
        loading={syncing}
        loadingLabel="Trying again…"
        onclick={runSync}>Try again</Button
      >
    {:else if sync?.state === 'unsupported'}
      <p class="description">Update the Istota app to get notifications on this {model}.</p>
    {:else if sync?.state === 'off'}
      <p class="description">This server is not set up to send notifications.</p>
    {/if}
  {/if}
  {#if error}<Alert appearance="inline" variant="danger" role="alert">{error}</Alert>{/if}
  {#if loading}
    <p class="caption">Loading devices…</p>
  {:else if devices.length}
    <ul class="devices">
      {#each devices as device (device.id)}
        <li>
          <div class="vstack" style:--vstack-gap="var(--space-1)">
            <span
              >{device.id === thisDeviceId ? `This ${model} · ` : ''}iOS {device.app_version} · …{device.token_tail}</span
            >
            {#if contentLabels[device.content]}<span class="caption"
                >{contentLabels[device.content]}</span
              >{/if}
            {#if device.stale_key && device.enrollment_state !== 'repair'}<Alert
                appearance="inline"
                variant="warn"
                >This server's notification key changed. Opening the Istota app on this device
                restores private previews.</Alert
              >{/if}
            {#if device.enrollment_state === 'repair'}<Alert appearance="inline" variant="warn"
                >Notifications to this device have stopped. Opening the Istota app on it turns them
                back on.</Alert
              >{/if}
            {#if device.last_error && device.enrollment_state === 'repair'}<p class="description">
                {device.last_error}
              </p>{:else if device.last_error}<Alert appearance="inline" variant="warn"
                >The latest notification to this device failed ({device.last_error}). This clears
                when one is delivered.</Alert
              >{/if}
          </div>
          {#if device.id !== thisDeviceId}<Button
              variant="secondary"
              size="sm"
              disabled={removing !== null}
              loading={removing === device.id}
              loadingLabel="Removing…"
              onclick={() => removeDevice(device.id)}
              ariaLabel={`Remove device ending ${device.token_tail}`}
            >
              Remove
            </Button>{/if}
        </li>
      {/each}
    </ul>
    {#if thisDeviceId !== null}
      <p class="description">
        To stop notifications on this {model}, turn them off for Istota in iOS Settings.
      </p>
    {/if}
    {#if otherDevices}
      <p class="description">
        A removed device that is still signed in registers again when the app is next opened on it.
      </p>
    {/if}
    {#if anyPrivate}
      <p class="description">
        Private previews are decrypted on the phone. Apple sees only a fixed alert and the badge
        count.
      </p>
    {/if}
  {:else if !error}
    <EmptyState size="sm">No devices registered.</EmptyState>
  {/if}
  {#if profile}
    <Field
      label="Chat notifications"
      badge={managedBadge(profile, 'push_chat_alerts')}
      hint="The account default for rooms without their own notification setting. Badge only counts unread messages without alerts; Off excludes them from alerts and the app badge."
    >
      <Select
        value={profile.push_chat_alerts ?? 'alerts'}
        options={chatOptions}
        disabled={isManaged(profile, 'push_chat_alerts')}
        ariaLabel="Chat notifications"
        fullWidth
        onValueChange={(value) => {
          if (profile) profile.push_chat_alerts = value as 'alerts' | 'badge' | 'off';
        }}
      />
    </Field>
    <Field label="Show message previews" checkbox badge={managedBadge(profile, 'push_preview')}>
      <Checkbox bind:checked={profile.push_preview} disabled={isManaged(profile, 'push_preview')} />
    </Field>
    {#if anyStandard || !anyPrivate}
      <p class="description">
        Standard previews send message text to Apple for display on your lock screen. Turn them off
        to send only a generic title, badge and link.
      </p>
    {/if}
  {/if}
</Card>

<style>
  .devices {
    list-style: none;
    padding: 0;
  }
  .devices li {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
    padding-block: var(--space-2);
  }
</style>
