<script lang="ts">
  /**
   * A relic, filling the window, with the viewer's notices over its bottom
   * edge. The frame's page is untrusted: it reaches the viewer through
   * `messages.ts` alone, and nothing it sends is drawn as markup.
   *
   * What is entered goes where `view` says: to the server, to this browser
   * (`visitor.ts`), or, in the owner's preview, nowhere.
   *
   * The frame lies inside the phone's safe areas, so its page never deals with
   * them (`document.py`). `back` draws a bar with a way out, for a window that
   * has none of its own (`way-back.ts`).
   */
  import { onDestroy } from 'svelte';
  import { ArrowLeft } from '@lucide/svelte';
  import { Alert, Button, IconButton, ShellHeader } from '@minot/ui';
  import { onKeyboardGeometry } from '$lib/platform/native';
  import { startPolling } from '@minot/ui/ui/polling.svelte';
  import { onDocumentVisible } from '@minot/ui/ui/visibility';
  import { outsideLink, pageMessage, type OutsideLink } from './messages';
  import { currentVersion, putData, type Refusal } from './remote';
  import { createSaver, type Change, type SaveResult } from './saver';
  import { audience, type OpenView } from './view';
  import { saveVisitorData, visitorData } from './visitor';

  let {
    view,
    reload,
    back = null,
    leave = () => {},
  }: {
    view: OpenView;
    reload: () => void;
    back?: string | null;
    leave?: (address: string) => void;
  } = $props();

  // A page is opened once, with one view.
  // svelte-ignore state_referenced_locally
  const { data, shared, check: checkAddress, line } = view;
  // The frame's page starts with these: `storage.js` reads them from its name.
  const entered = shared === undefined ? undefined : JSON.stringify(visitorData(shared));
  const forReader = line?.kind === 'reader' || line?.kind === 'reader_together';
  const elsewhere =
    line?.kind === 'reader_together' || line?.kind === 'owner_together'
      ? 'by someone else or on another device'
      : 'on another device';

  const VERSION_CHECK_MS = 5 * 60_000;
  // How long a button is on screen before it works, where a finger may already be
  // on its way down: a page's new address, and a reload that loses something.
  const TAP_DELAY_MS = 600;
  const RELOAD_WAIT_MS = 2000;

  let frame = $state<HTMLIFrameElement>();
  let link = $state<OutsideLink | null>(null);
  let linkReady = $state(false);
  let saved = $state<SaveResult>('saved');
  let refusal = $state<Refusal | null>(null);
  let version = $state<string | null>(null);
  let putOff = $state<string | null>(null);
  let reloading = $state(false);
  let changedElsewhere = $state(false);
  // A reload, or going back, that was asked for and would lose something.
  let reloadHeld = $state(false);
  let backHeld = $state(false);
  let anywayReady = $state(false);
  let leaving = false;
  let goingBack = false;
  // The iOS app lays its keyboard over the page and says how tall it is.
  let keyboard = $state(0);

  const updated = $derived(version !== null && version !== view.version && version !== putOff);

  // The server's count of changes to the entries, as this page last heard it.
  // svelte-ignore state_referenced_locally
  let known = view.data_version;
  // The owner keeps entries apart now, and this page was opened while they were used together.
  let apart = $state(false);
  let saving = false;
  let savesBegun = 0;

  function heard(count: number) {
    if (count !== known) changedElsewhere = true;
    known = count;
  }

  async function save(change: Change): Promise<SaveResult> {
    if (data === undefined) return shared === undefined ? 'saved' : saveVisitorData(shared, change);
    saving = true;
    savesBegun += 1;
    try {
      const answer = await putData(data, change);
      if (typeof answer === 'string') return answer;
      heard(answer.before);
      known = answer.after;
      return 'saved';
    } finally {
      saving = false;
    }
  }

  const saver = createSaver(save, (result) => {
    saved = result;
    if (data !== undefined && result !== 'failed') apart = result === 'apart';
    if (!saver.unsaved()) reloadHeld = backHeld = false;
    if (result === 'signed_out' || result === 'no_access') refusal = result;
    // Kept by this browser, it says nothing of what the server allows.
    else if (result === 'saved' && data !== undefined) refusal = null;
  });

  let linkTimer: ReturnType<typeof setTimeout> | undefined;
  let anywayTimer: ReturnType<typeof setTimeout> | undefined;

  function offer(next: OutsideLink) {
    if (next.href === link?.href) return;
    link = next;
    linkReady = false;
    clearTimeout(linkTimer);
    linkTimer = setTimeout(() => (linkReady = true), TAP_DELAY_MS);
  }

  function closeLink() {
    clearTimeout(linkTimer);
    link = null;
  }

  function onMessage(event: MessageEvent) {
    // The frame's origin is opaque, so its window is the only thing that tells
    // it from any other sender.
    if (!frame || event.source !== frame.contentWindow) return;
    const message = pageMessage(event.data);
    if (!message) return;
    if (message.type !== 'open') {
      saver.add(message);
      return;
    }
    const next = outsideLink(message.url);
    if (next) offer(next);
  }

  // Here rather than in an effect: the frame's page may write as soon as it
  // starts, and the frame is only made after this script has run.
  window.addEventListener('message', onMessage);

  async function check(address: string) {
    const begun = savesBegun;
    const duringSave = saving;
    const answer = await currentVersion(address);
    if (answer === 'signed_out' || answer === 'no_access') refusal = answer;
    else if (typeof answer !== 'string') {
      version = answer.version;
      refusal = null;
      // Beside a save of this page's own, nobody can say whose change was counted.
      if (data === undefined || duringSave || begun !== savesBegun) return;
      apart = answer.data_version === null;
      if (answer.data_version !== null) heard(answer.data_version);
    }
  }

  function onHidden() {
    if (document.visibilityState === 'hidden') void saver.flush();
  }

  document.addEventListener('visibilitychange', onHidden);
  const stop = [
    checkAddress ? startPolling(() => check(checkAddress), VERSION_CHECK_MS) : () => {},
    onDocumentVisible(() => void saver.flush()),
    onKeyboardGeometry((height) => (keyboard = height)),
    () => document.removeEventListener('visibilitychange', onHidden),
    () => window.removeEventListener('message', onMessage),
    () => clearTimeout(linkTimer),
    () => clearTimeout(anywayTimer),
  ];
  onDestroy(() => stop.forEach((end) => end()));

  function askBeforeLeaving(event: BeforeUnloadEvent) {
    if (saved === 'saved' || leaving) return;
    event.preventDefault();
    // For a browser that goes by the older way alone.
    event.returnValue = true;
  }

  // Only while it can matter: a page with this listener is not kept for Back.
  $effect(() => {
    if (data === undefined || saved === 'saved') return;
    window.addEventListener('beforeunload', askBeforeLeaving);
    return () => window.removeEventListener('beforeunload', askBeforeLeaving);
  });

  /** Tries to save everything for a moment, and answers whether nothing is left. */
  async function allSaved(): Promise<boolean> {
    let waited = false;
    const enough = new Promise<void>((resolve) =>
      setTimeout(() => {
        waited = true;
        resolve();
      }, RELOAD_WAIT_MS),
    );
    const saveAll = async () => {
      // Again for what the page writes meanwhile.
      do await saver.flush();
      while (saver.unsaved() && saved === 'saved' && !waited);
    };
    await Promise.race([saveAll(), enough]);
    return !saver.unsaved();
  }

  function offerAnyway() {
    anywayReady = false;
    clearTimeout(anywayTimer);
    anywayTimer = setTimeout(() => (anywayReady = true), TAP_DELAY_MS);
  }

  async function reloadSaved() {
    reloading = true;
    if (await allSaved()) {
      reload();
      return;
    }
    reloading = false;
    reloadHeld = true;
    offerAnyway();
  }

  async function goBack(event: MouseEvent) {
    // With nothing to save it is an ordinary link.
    if (!back || !saver.unsaved()) return;
    event.preventDefault();
    if (goingBack) return;
    goingBack = true;
    const nothingLeft = await allSaved();
    goingBack = false;
    if (nothingLeft) {
      leave(back);
      return;
    }
    backHeld = true;
    offerAnyway();
  }

  function backAnyway() {
    leaving = true;
    if (back) leave(back);
  }

  function reloadAnyway() {
    leaving = true;
    reload();
  }

  function later() {
    putOff = version;
    changedElsewhere = false;
    reloadHeld = false;
  }
</script>

<div class="viewer" class:over-keyboard={keyboard > 0} style:bottom="{keyboard}px">
  {#if back}
    <div class="viewer-bar">
      <ShellHeader title={view.title}>
        {#snippet leading()}
          <IconButton
            label="Back"
            icon={ArrowLeft}
            iconSize="lg"
            touchTarget
            href={back}
            onclick={goBack}
          />
        {/snippet}
      </ShellHeader>
    </div>
  {/if}
  <div class="viewer-stage" class:under-bar={back} class:over-line={line}>
    <!-- `sandbox` and `name` stay before `src`. -->
    <iframe
      bind:this={frame}
      class="relic-frame"
      sandbox={view.sandbox}
      name={entered}
      referrerpolicy="no-referrer"
      title={view.title}
      src={view.document}
    ></iframe>

    <div class="viewer-notices">
      {#if refusal && view.device}
        <Alert variant="warn" title="This device can no longer open this page" role="status">
          <p>
            What you change here isn’t saved. Ask for a new link to this page and open it in this
            browser, and it will be. Keep this page open.
          </p>
        </Alert>
      {:else if refusal === 'no_access'}
        <Alert
          variant="warn"
          title={forReader
            ? 'This page is no longer shared with you'
            : 'You can no longer open this page'}
          role="status"
        >
          {#if data === undefined}
            <p>It stays here until you close it, and then it does not open again.</p>
          {:else if forReader}
            <p>
              It stays here until you close it, and then it does not open again. What you change
              here isn’t saved.
            </p>
          {:else}
            <p>
              It was removed, or this browser is signed in as somebody else. What you change here
              isn’t saved.
            </p>
          {/if}
        </Alert>
      {:else if refusal}
        <Alert variant="warn" title="You are signed out" role="status">
          {#if data === undefined}
            <p>What you enter is kept in this browser. Sign in to open this page again later.</p>
          {:else}
            <p>What you change here isn’t saved until you sign in again. Keep this page open.</p>
          {/if}
          <div class="viewer-actions">
            <Button variant="primary" href={view.sign_in} target="_blank" rel="noopener"
              >Sign in</Button
            >
          </div>
        </Alert>
      {/if}

      {#if (saved !== 'saved' || apart) && (!refusal || data === undefined)}
        <Alert variant="warn" title="Not saved" role="status">
          {#if data === undefined}
            This browser does not keep what you enter here, so it is gone when you close the page.
          {:else if apart}
            Everybody has their own entries here now, so what you change on this page isn’t kept.
            Open it again to start your own.
          {:else if saved === 'full'}
            This page has more to save than there is room for. If you close it, what isn’t saved is
            lost.
          {:else}
            Istota keeps trying while this page is open. If you close it, what isn’t saved is lost.
          {/if}
        </Alert>
      {/if}

      {#if backHeld}
        <Alert variant="warn" title="Leave this page?" role="status">
          <p>Some of what you entered isn’t saved yet. Leaving now loses it.</p>
          <div class="viewer-actions">
            <Button variant="danger" onclick={backAnyway} disabled={!anywayReady}
              >Leave anyway</Button
            >
            <Button variant="secondary" onclick={() => (backHeld = false)}>Stay</Button>
          </div>
        </Alert>
      {/if}

      {#if (updated || changedElsewhere) && refusal !== 'no_access'}
        <Alert variant="info" title={updated ? 'Updated' : `Changed ${elsewhere}`} role="status">
          {#if reloadHeld}
            <p>Some of what you entered isn’t saved yet. Reloading now loses it.</p>
          {:else if updated && changedElsewhere}
            <p>
              There is a newer version of this page, and what is saved in it was changed {elsewhere}.
            </p>
          {:else if updated}
            <p>There is a newer version of this page.</p>
          {:else}
            <p>This page shows what was saved before that.</p>
          {/if}
          <div class="viewer-actions">
            {#if reloadHeld}
              <Button variant="danger" onclick={reloadAnyway} disabled={!anywayReady}
                >Reload anyway</Button
              >
            {:else}
              <Button variant="primary" onclick={reloadSaved} disabled={reloading}>Reload</Button>
            {/if}
            <Button variant="secondary" onclick={later} disabled={reloading}>Later</Button>
          </div>
        </Alert>
      {/if}

      {#if link}
        <Alert variant="info" title="Open {link.place}?" role="status">
          <p class="viewer-address">{link.href}</p>
          <div class="viewer-actions">
            <Button
              variant="primary"
              href={link.href}
              target="_blank"
              rel="noopener noreferrer"
              disabled={!linkReady}
              onclick={() => setTimeout(closeLink)}>Open</Button
            >
            <Button variant="secondary" onclick={closeLink}>Not now</Button>
          </div>
        </Alert>
      {/if}
    </div>
  </div>
  {#if line}
    <footer class="viewer-line caption">
      {#if line.kind === 'link'}
        Shared from {line.name}
      {:else if line.kind === 'preview'}
        Preview: what anyone with the link would see
      {:else if line.kind === 'owner_together'}
        What you enter is shared with {audience(line.people, line.groups)}
      {:else if line.kind === 'reader_together'}
        Shared by {line.name}. Everyone it is shared with sees what you enter.
      {:else}
        Shared by {line.name}
      {/if}
    </footer>
  {/if}
</div>

<style>
  .viewer {
    position: fixed;
    inset: 0;
    display: flex;
    flex-direction: column;
    background: var(--surface-base);
  }

  /* The app nav's fill, which the phone's status bar is coloured from too. */
  .viewer-bar {
    /* Whole pixels, or the frame's own white shows as a line at its edge. */
    --app-bar-height: 2.625rem;
    --touch-target-w: var(--touch-comfort);
    --touch-target-h: var(--touch-comfort);
    padding: var(--safe-top) var(--safe-right) 0 var(--safe-left);
    background: var(--surface-card);
  }

  .viewer-bar :global(a) {
    flex: none;
  }

  .viewer-bar :global(h1) {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .viewer-stage {
    position: relative;
    flex: 1;
    min-height: 0;
    margin: var(--safe-top) var(--safe-right) var(--safe-bottom) var(--safe-left);
  }

  /* The bar has the window's top edge, and the line its bottom one. */
  .viewer-stage.under-bar {
    margin-top: 0;
  }

  .viewer-stage.over-line,
  .over-keyboard .viewer-stage {
    margin-bottom: 0;
  }

  .relic-frame {
    display: block;
    width: 100%;
    height: 100%;
    border: 0;
    /* What a browser puts behind a page of its own that sets no background.
       design-lint-allow-begin: the page's canvas, not the app's */
    background: white;
    /* design-lint-allow-end */
  }

  /* Below the frame and not over it, so the page can neither draw it nor cover it. */
  .viewer-line {
    padding: var(--space-1) max(var(--space-3), var(--safe-right))
      max(var(--space-1), var(--safe-bottom)) max(var(--space-3), var(--safe-left));
    border-top: 1px solid var(--border-default);
    background: var(--surface-base);
    text-align: center;
    /* Two lines on a phone, and not one word alone on the second. */
    text-wrap: balance;
    overflow-wrap: anywhere;
  }

  .viewer-notices {
    position: absolute;
    z-index: var(--z-notice);
    left: var(--space-3);
    right: var(--space-3);
    bottom: var(--space-3);
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    max-width: 28rem;
    margin-inline: auto;
    /* A host or an address can be one long word. */
    overflow-wrap: anywhere;
    /* The page under the gaps stays usable. */
    pointer-events: none;
    --control-height-md: var(--public-control-height);
    --control-radius: var(--public-control-radius);
  }

  .viewer-notices > :global(*) {
    box-sizing: border-box;
    pointer-events: auto;
    box-shadow: var(--shadow-overlay), var(--shadow-lg);
  }

  .viewer-address {
    max-height: 6rem;
    overflow-y: auto;
    font-family: var(--font-mono);
  }

  .viewer-actions {
    display: flex;
    gap: var(--space-2);
  }

  .viewer-actions > :global(*) {
    flex: 1;
  }
</style>
