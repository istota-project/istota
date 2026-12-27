<script lang="ts">
  /**
   * Relics → Share: who may open one relic, members, groups and anyone with
   * its public link, whether those who were picked use what is saved in it,
   * which version they get, and for how long.
   *
   * Opening reads which version the relic has now. Sharing names that version,
   * so one saved in between is refused rather than shared unseen. A relic that
   * is shared shows who has it, and the same choices again change it. Change
   * names the version others have now, so somebody can be added without giving
   * everybody a newer page. The link gives access, so it is held here alone.
   */
  import { onDestroy, untrack } from 'svelte';
  import {
    AuthError,
    getRelicShare,
    relicSourceAddress,
    shareRelic,
    type Relic,
    type RelicShareChoices,
    type RelicShareState,
  } from '$lib/api';
  import type { ShareDays, ShareVersion } from '$lib/publicApi';
  import { Alert, Badge, Button, CopyField, Field, Modal, Timestamp } from '@minot/ui';
  import { latest } from '@minot/ui/ui/latest';
  import { READER_MARKS, readerName } from './audience';
  import ShareAudience from './ShareAudience.svelte';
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
  let picks = $state<string[]>([]);
  let link = $state(false);
  let entries = $state<RelicShareChoices['entries']>('apart');
  /** Change was pressed, and not a button that shares the new version. */
  let changing = $state(false);
  const requests = latest();
  onDestroy(() => requests.dispose());

  const share = $derived(current?.share ?? null);
  const asking = $derived(!!current?.digest && (!share || choosing));
  const readers = $derived(share?.readers ?? []);
  /** Nobody to pick, on a server with one member: then sharing is the link. */
  const linkOnly = $derived(
    !current?.options.users.length && !current?.options.groups.length && !readers.length,
  );
  const byLink = $derived(linkOnly || link);
  /** The version others have stays, though the relic may have a newer one. */
  const kept = $derived(
    changing && version === 'this' && share && !share.follows && !share.missing
      ? share.digest
      : null,
  );
  const linkNote = $derived.by(() => {
    if (!share?.by_link) return 'No sign-in is needed.';
    if (!byLink) return 'The link there is now stops working for good.';
    return share.address
      ? 'The link stays the same.'
      : 'A new link replaces the one that cannot be shown.';
  });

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

  /** Everybody the owner may leave picked. */
  function namesIn({ options, share: held }: RelicShareState): Set<string> {
    return new Set([
      ...options.users.map(({ id }) => `user:${id}`),
      ...options.groups.map(({ id }) => `group:${id}`),
      ...(held?.readers ?? []).map(({ kind, id }) => `${kind}:${id}`),
    ]);
  }

  /** With nobody left the entries are apart again: whoever is picked next was not who they were for. */
  function pick(next: string[]) {
    picks = next;
    if (!next.length) entries = 'apart';
  }

  function picked(kind: 'user' | 'group'): string[] {
    const prefix = `${kind}:`;
    return picks.filter((pick) => pick.startsWith(prefix)).map((pick) => pick.slice(prefix.length));
  }

  async function load() {
    if (!relic) return;
    const isCurrent = requests.next();
    loadError = '';
    try {
      const answer = await getRelicShare(relic.id);
      if (!isCurrent()) return;
      current = answer;
      const offered = namesIn(answer);
      pick(picks.filter((name) => offered.has(name)));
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
    try {
      const answer = await shareRelic(relic.id, {
        digest: kept ?? current.digest,
        version,
        days: days === 'none' ? null : days === '7' ? 7 : 30,
        link: byLink,
        users: picked('user'),
        groups: picked('group'),
        entries,
      });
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

  /** Back to the choices, as they are now. `change` keeps the version others have. */
  function choose(next: ShareVersion, { change = false } = {}) {
    changing = change;
    picks = readers.map(({ kind, id }) => `${kind}:${id}`);
    link = !!share?.by_link;
    entries = share?.together ? 'together' : 'apart';
    version = next;
    days = share?.expires_at ? '30' : 'none';
    refusal = '';
    choosing = true;
  }

  function start() {
    refusal = '';
    choosing = false;
    changing = false;
    pick([]);
    link = false;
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
      This server has no public address, so the page opens on this computer only.
    </Alert>
  {/if}
{/snippet}

{#snippet whoCanOpen()}
  {#if current}
    <ShareAudience
      options={current.options}
      held={readers}
      bind:picks={() => picks, pick}
      bind:link
      bind:entries
      {linkNote}
    />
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
        audience={linkOnly ? undefined : whoCanOpen}
        bind:version
        versionNote={kept && share?.older
          ? 'Others keep the version you shared, which is older than yours. “Open the page” shows yours.'
          : undefined}
        bind:days
      />
      {#if linkOnly && share}
        <p class="caption">{linkNote}</p>
      {/if}
      {@render thisComputerOnly()}
    </div>
  {:else if share}
    <div class="share">
      {#if share.missing}
        <Alert appearance="inline" variant="warn">
          The shared copy is missing, so the page opens for nobody you shared it with.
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
      {#if readers.length}
        <Field label="People and groups">
          <ul class="list-reset readers">
            {#each readers as reader (`${reader.kind}:${reader.id}`)}
              <li class="hstack wrap">
                <span class="reader">{readerName(reader.kind, reader.label)}</span>
                {#if reader.state !== 'ok'}
                  <Badge size="sm" variant="warn">{READER_MARKS[reader.state]}</Badge>
                {/if}
              </li>
            {/each}
          </ul>
        </Field>
      {/if}
      {#if share.address}
        <CopyField
          label="Link"
          value={share.address}
          description="Anyone who has it can open the page."
          monospace
        />
      {:else if share.by_link}
        <Alert appearance="inline" variant="warn">
          The link works, but it cannot be shown again. Press Change and share it again for a new
          one.
        </Alert>
      {/if}
      {#if readers.length && current.page_address}
        <CopyField
          label="Page address"
          value={current.page_address}
          description="Opens for the people and groups you picked, once they are signed in."
          monospace
        />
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
        {share.together
          ? 'Everyone you picked sees and changes the same entries, also yours.'
          : 'What you saved in the page is not shared.'}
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
      <Button
        variant="primary"
        loading={sharing}
        loadingLabel="Sharing…"
        disabled={!byLink && !picks.length}
        onclick={submit}>Share</Button
      >
    {:else if share && relic}
      <Button variant="secondary" onclick={() => relic && onStop(relic)}>Stop sharing</Button>
      <Button
        variant="secondary"
        onclick={() => choose(share.follows ? 'later' : 'this', { change: true })}>Change</Button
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

  .share p,
  .line {
    margin: 0;
  }

  .readers {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }

  .reader {
    overflow-wrap: anywhere;
  }
</style>
