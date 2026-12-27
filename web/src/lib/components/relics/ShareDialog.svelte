<script lang="ts">
  /**
   * Relics → Share: a public link to one relic.
   *
   * Opening reads which version the relic has now. Sharing names that version,
   * so one saved in between is refused rather than shared unseen. A relic that
   * is shared shows its link, and the same choices again change what the link
   * serves and for how long. The link gives access, so it is held here alone.
   */
  import { onDestroy, untrack } from 'svelte';
  import {
    AuthError,
    getRelicShare,
    relicSourceAddress,
    shareRelic,
    type Relic,
    type RelicShareState,
  } from '$lib/api';
  import type { ShareDays, ShareVersion } from '$lib/publicApi';
  import { Alert, Button, CopyField, Modal, Timestamp } from '@minot/ui';
  import { latest } from '@minot/ui/ui/latest';
  import ShareChoices from './ShareChoices.svelte';

  interface Props {
    open: boolean;
    relic: Relic | null;
    botName: string;
    /** The relic's share, or the relic itself, is not what the page shows. */
    onChanged: () => void | Promise<void>;
    /** Stop sharing was pressed. The page asks first. */
    onStop: (relic: Relic) => void;
    /** A request answered 401: the page ends the session. */
    onAuthLost: () => void;
  }

  let { open = $bindable(), relic, botName, onChanged, onStop, onAuthLost }: Props = $props();

  const LOAD_ERROR = 'What is shared could not be loaded.';
  const SHARE_ERROR = 'The relic could not be shared.';
  const GONE = 'This relic no longer exists.';

  let current = $state<RelicShareState | null>(null);
  let loadError = $state('');
  /** Why the last Share did not work. */
  let refusal = $state('');
  /** The choices are up for a relic that is shared already. */
  let choosing = $state(false);
  let sharing = $state(false);
  let version = $state<ShareVersion>('this');
  let days = $state<ShareDays>('30');
  const requests = latest();
  onDestroy(() => requests.dispose());

  const share = $derived(current?.share ?? null);
  const asking = $derived(!!current?.digest && (!share || choosing));

  /** True when it was dealt with here. */
  function lost(e: unknown): boolean {
    if (!(e instanceof AuthError)) return false;
    onAuthLost();
    return true;
  }

  function messageOf(e: unknown, fallback: string): string {
    const { status } = e as { status?: number };
    if (status === 404) return GONE;
    return status === 409 ? (e as Error).message : fallback;
  }

  async function load() {
    if (!relic) return;
    const isCurrent = requests.next();
    loadError = '';
    try {
      const answer = await getRelicShare(relic.id);
      if (isCurrent()) current = answer;
    } catch (e) {
      if (!isCurrent() || lost(e)) return;
      loadError = messageOf(e, LOAD_ERROR);
      if (loadError === GONE) void onChanged();
    }
  }

  async function submit() {
    if (!relic || !current?.digest || sharing) return;
    const isCurrent = requests.next();
    sharing = true;
    refusal = '';
    const length = days === 'none' ? null : days === '7' ? 7 : 30;
    try {
      const answer = await shareRelic(relic.id, current.digest, version, length);
      if (!isCurrent()) return;
      current = answer;
      choosing = false;
    } catch (e) {
      if (!isCurrent() || lost(e)) return;
      refusal = messageOf(e, SHARE_ERROR);
      // The next press is for the version there is now, which they were told to look at.
      if ((e as { status?: number }).status === 409) await load();
    } finally {
      sharing = false;
      void onChanged();
    }
  }

  /** Back to the choices, as they are now, for the version there is now. */
  function choose(next: ShareVersion) {
    version = next;
    days = share?.expires_at ? '30' : 'none';
    refusal = '';
    choosing = true;
  }

  function start() {
    refusal = '';
    choosing = false;
    version = 'this';
    days = '30';
    void load();
  }

  function stop() {
    requests.next();
    current = null;
    loadError = '';
  }

  let wasOpen = false;
  $effect(() => {
    const isOpen = open;
    untrack(() => {
      if (isOpen && !wasOpen) start();
      else if (!isOpen && wasOpen) stop();
      wasOpen = isOpen;
    });
  });
</script>

{#snippet thisComputerOnly()}
  {#if current?.this_computer_only}
    <Alert appearance="inline" variant="warn">
      This server has no public address, so the link opens on this computer only.
    </Alert>
  {/if}
{/snippet}

<Modal bind:open title="Share" description={relic?.title} width="26rem" busy={sharing}>
  {#if loadError}
    <Alert appearance="inline" variant="danger" role="alert">
      {loadError}
      {#snippet actions()}
        {#if loadError !== GONE}
          <Button variant="secondary" size="sm" onclick={load}>Try again</Button>
        {/if}
      {/snippet}
    </Alert>
  {:else if !current}
    <p class="caption line">Loading…</p>
  {:else if asking && relic}
    <div class="share">
      {#if refusal}
        <Alert appearance="inline" variant="danger" role="alert">{refusal}</Alert>
      {/if}
      <ShareChoices
        {botName}
        preview={relic.address}
        source={relicSourceAddress(relic.id)}
        bind:version
        bind:days
      />
      {#if share}
        <p class="caption">The link stays the same.</p>
      {/if}
      {@render thisComputerOnly()}
    </div>
  {:else if share}
    <div class="share">
      {#if share.missing}
        <Alert appearance="inline" variant="warn">
          The shared copy is missing, so the link opens nothing.
          {#snippet actions()}
            <Button variant="secondary" size="sm" onclick={() => choose('this')}>Share again</Button
            >
          {/snippet}
        </Alert>
      {:else if share.older}
        <Alert appearance="inline" variant="info">
          The shared version is older than yours.
          {#snippet actions()}
            <Button variant="secondary" size="sm" onclick={() => choose('this')}
              >Share the new version</Button
            >
          {/snippet}
        </Alert>
      {/if}
      {#if share.address}
        <CopyField label="Link" value={share.address} monospace />
      {:else}
        <Alert appearance="inline" variant="warn">
          The link works, but it cannot be shown again. Stop sharing and share again for a new one.
        </Alert>
      {/if}
      <p class="description">
        {share.follows ? 'This and later versions' : 'One version'} ·
        {#if share.expires_at}
          until <Timestamp value={share.expires_at} />
        {:else}
          until you stop it
        {/if}
      </p>
      {@render thisComputerOnly()}
      <p class="caption">
        Anyone with the link can open the page. What you saved in it is not shared.
      </p>
    </div>
  {:else}
    <p class="line">The page’s file is gone. Ask {botName} to save it again.</p>
  {/if}

  {#snippet footer()}
    {#if asking}
      <Button
        variant="secondary"
        disabled={sharing}
        onclick={() => (share ? (choosing = false) : (open = false))}
        >{share ? 'Back' : 'Cancel'}</Button
      >
      <Button variant="primary" loading={sharing} loadingLabel="Sharing…" onclick={submit}
        >Share</Button
      >
    {:else if share && relic}
      <Button variant="secondary" onclick={() => relic && onStop(relic)}>Stop sharing</Button>
      <Button variant="secondary" onclick={() => choose(share.follows ? 'later' : 'this')}
        >Change</Button
      >
      <Button variant="primary" onclick={() => (open = false)}>Done</Button>
    {:else}
      <Button variant="secondary" onclick={() => (open = false)}>Close</Button>
    {/if}
  {/snippet}
</Modal>

<style>
  .share {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }

  .share > p,
  .line {
    margin: 0;
  }
</style>
