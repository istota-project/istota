<script lang="ts">
  import { onMount } from 'svelte';
  import {
    getGarminStatus,
    connectGarmin,
    submitGarminMfa,
    disconnectGarmin,
    syncGarmin,
    importGarminTracks,
    type GarminStatus,
  } from '$lib/api';
  import { Alert, Badge, Button, Card, ConfirmDialog, Field, Input, Timestamp } from '@minot/ui';

  let loading = $state(true);
  let busy = $state(false);
  let error = $state('');
  let info = $state('');

  let status: GarminStatus = $state({
    connected: false,
    email: null,
    last_sync: null,
    error: null,
  });

  // Connect flow state.
  let mode: 'idle' | 'mfa' = $state('idle');
  let emailInput = $state('');
  let passwordInput = $state('');
  let mfaCodeInput = $state('');
  let confirmingDisconnect = $state(false);

  async function refresh() {
    loading = true;
    error = '';
    try {
      status = await getGarminStatus();
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to load Garmin status';
    } finally {
      loading = false;
    }
  }

  // L3: clear stale banners on the next user-initiated action so the
  // green "Sync complete" message doesn't linger forever and the
  // previous red error doesn't bleed into the new attempt.
  function resetBanners() {
    error = '';
    info = '';
  }

  async function startConnect() {
    busy = true;
    resetBanners();
    try {
      const resp = await connectGarmin(emailInput, passwordInput);
      if (resp.status === 'mfa_required') {
        mode = 'mfa';
        info = resp.prompt || 'Enter Garmin MFA code';
      } else if (resp.status === 'ok') {
        passwordInput = '';
        await refresh();
        info = 'Connected to Garmin Connect.';
      } else {
        error = resp.error || 'Garmin connect failed';
      }
    } catch (e) {
      error = e instanceof Error ? e.message : 'Garmin connect failed';
    } finally {
      busy = false;
    }
  }

  async function submitMfa() {
    busy = true;
    resetBanners();
    try {
      const resp = await submitGarminMfa(mfaCodeInput);
      if (resp.status === 'ok') {
        mode = 'idle';
        mfaCodeInput = '';
        passwordInput = '';
        await refresh();
        info = 'Connected to Garmin Connect.';
      } else {
        error = resp.error || 'MFA verification failed';
      }
    } catch (e) {
      error = e instanceof Error ? e.message : 'MFA verification failed';
    } finally {
      busy = false;
    }
  }

  async function syncNow() {
    busy = true;
    resetBanners();
    try {
      const r = await syncGarmin(7);
      if (r.auth_error) {
        error = 'Garmin token expired — please reconnect.';
        await refresh();
      } else {
        info = `Sync complete: ${r.inserted} added, ${r.skipped} already present, ${r.errored} errors.`;
        await refresh();
      }
    } catch (e) {
      error = e instanceof Error ? e.message : 'Sync failed';
    } finally {
      busy = false;
    }
  }

  async function importTracks() {
    busy = true;
    resetBanners();
    try {
      const r = await importGarminTracks(30);
      if (r.activities === 0) {
        info = 'No new GPS activities to import in the last 30 days.';
      } else {
        info = `Imported ${r.inserted} track points from ${r.activities} activit${r.activities === 1 ? 'y' : 'ies'} into your location history.`;
      }
    } catch (e) {
      error = e instanceof Error ? e.message : 'Track import failed';
    } finally {
      busy = false;
    }
  }

  async function doDisconnect() {
    busy = true;
    resetBanners();
    try {
      await disconnectGarmin();
      emailInput = '';
      passwordInput = '';
      mode = 'idle';
      await refresh();
      info = 'Disconnected from Garmin Connect.';
    } catch (e) {
      error = e instanceof Error ? e.message : 'Disconnect failed';
    } finally {
      busy = false;
    }
  }

  onMount(refresh);
</script>

<!-- By name: a snippet called `status` would shadow the loaded payload. -->
{#snippet statusPill()}
  {#if !loading}
    {#if status.connected && status.error === 'token_expired'}
      <Badge variant="danger">Reconnect needed</Badge>
    {:else}
      <Badge variant={status.connected ? 'success' : 'neutral'}>
        {status.connected ? 'Connected' : 'Not connected'}
      </Badge>
    {/if}
  {/if}
{/snippet}

<Card
  title="Garmin Connect"
  description="Connect once for both Health and Location. Sync daily summaries (sleep, stress, body battery, steps, SpO₂, HRV, VO₂ max, resting HR, body composition) into your stats, and import GPS tracks from watch-recorded runs, hikes, and walks into your location history."
  status={statusPill}
>
  {#if loading}
    <p class="caption">Loading…</p>
  {:else if status.connected}
    <div class="status-row">
      <div>
        <div class="label muted">Connected as</div>
        <div class="value">{status.email || '—'}</div>
      </div>
      <div>
        <div class="label muted">Last sync</div>
        <div class="value">
          <Timestamp value={status.last_sync} format="datetime" empty="never" />
        </div>
      </div>
    </div>
    {#if status.error}
      <Alert appearance="inline" variant="danger">
        {status.error === 'token_expired' ? 'Token expired — please reconnect.' : status.error}
      </Alert>
    {/if}
    <div class="actions">
      <Button variant="primary" onclick={syncNow} loading={busy} loadingLabel="Working…">
        Sync health data
      </Button>
      <Button variant="secondary" onclick={importTracks} loading={busy} loadingLabel="Working…">
        Import GPS tracks
      </Button>
      <Button variant="secondary" onclick={() => (confirmingDisconnect = true)} disabled={busy}
        >Disconnect</Button
      >
    </div>
  {:else if mode === 'mfa'}
    <Field label="MFA code" hint="6-digit code from your Garmin authenticator app">
      <Input
        type="text"
        inputmode="numeric"
        autocomplete="one-time-code"
        bind:value={mfaCodeInput}
        placeholder="000000"
      />
    </Field>
    <div class="actions">
      <Button
        variant="primary"
        onclick={submitMfa}
        disabled={!mfaCodeInput}
        loading={busy}
        loadingLabel="Verifying…"
      >
        Verify
      </Button>
      <Button variant="secondary" onclick={() => (mode = 'idle')} disabled={busy}>Cancel</Button>
    </div>
  {:else}
    <Field label="Email">
      <Input type="email" bind:value={emailInput} autocomplete="username" />
    </Field>
    <Field
      label="Password"
      hint="Credentials are used only during the OAuth exchange and are not stored."
    >
      <Input type="password" bind:value={passwordInput} autocomplete="current-password" />
    </Field>
    <div class="actions">
      <Button
        variant="primary"
        onclick={startConnect}
        disabled={!emailInput || !passwordInput}
        loading={busy}
        loadingLabel="Connecting…"
      >
        Connect
      </Button>
    </div>
  {/if}

  {#if error}
    <Alert appearance="inline" variant="danger" role="alert">{error}</Alert>
  {/if}
  {#if info}
    <Alert appearance="inline" variant="success" role="status">{info}</Alert>
  {/if}
</Card>

<ConfirmDialog
  bind:open={confirmingDisconnect}
  title="Disconnect Garmin"
  message={'Are you sure you want to disconnect Garmin? The daily sync stops; what is already ' +
    'stored stays. To connect again you need your Garmin password, and the second factor if ' +
    'your account uses one.'}
  confirmLabel="Disconnect"
  onConfirm={doDisconnect}
/>

<style>
  .status-row {
    display: flex;
    gap: var(--space-8);
    flex-wrap: wrap;
    margin-bottom: var(--space-3);
  }
  .label {
    font-size: var(--text-sm);
  }
  .value {
    font-size: var(--text-base);
  }
  .actions {
    display: flex;
    gap: var(--space-2);
    margin-top: var(--space-3);
  }
</style>
