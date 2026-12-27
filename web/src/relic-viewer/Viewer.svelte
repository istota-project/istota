<script lang="ts">
  /**
   * A relic, filling the window, with the viewer's notices over its bottom
   * edge. The frame's page is untrusted: it reaches the viewer through
   * `messages.ts` alone, and nothing it sends is drawn as markup.
   */
  import { onDestroy } from 'svelte';
  import { Alert, Button } from '@minot/ui';
  import { startPolling } from '@minot/ui/ui/polling.svelte';
  import { onDocumentVisible } from '@minot/ui/ui/visibility';
  import { outsideLink, pageMessage, type OutsideLink } from './messages';
  import { currentVersion, putData } from './remote';
  import { createSaver, type SaveResult } from './saver';
  import type { OpenView } from './view';

  let { view, reload }: { view: OpenView; reload: () => void } = $props();

  const VERSION_CHECK_MS = 5 * 60_000;
  // How long a new address is on screen before it can be opened, so that a page
  // cannot put one under a finger that is already on its way down.
  const LINK_DELAY_MS = 600;
  const RELOAD_WAIT_MS = 2000;

  let frame = $state<HTMLIFrameElement>();
  let link = $state<OutsideLink | null>(null);
  let linkReady = $state(false);
  let saved = $state<SaveResult>('saved');
  let signedOut = $state(false);
  let version = $state<string | null>(null);
  let putOff = $state<string | null>(null);
  let reloading = $state(false);

  const updated = $derived(version !== null && version !== view.version && version !== putOff);

  const saver = createSaver(
    (change) => putData(view.data, change),
    (result) => {
      saved = result;
      if (result === 'signed_out') signedOut = true;
      else if (result === 'saved') signedOut = false;
    },
  );

  let linkTimer: ReturnType<typeof setTimeout> | undefined;

  function offer(next: OutsideLink) {
    if (next.href === link?.href) return;
    link = next;
    linkReady = false;
    clearTimeout(linkTimer);
    linkTimer = setTimeout(() => (linkReady = true), LINK_DELAY_MS);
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

  async function check() {
    const answer = await currentVersion(view.check);
    if (answer === 'signed_out') signedOut = true;
    else if (answer !== 'failed') {
      version = answer.version;
      signedOut = false;
    }
  }

  function onHidden() {
    if (document.visibilityState === 'hidden') void saver.flush();
  }

  document.addEventListener('visibilitychange', onHidden);
  const stop = [
    startPolling(check, VERSION_CHECK_MS),
    onDocumentVisible(() => void saver.flush()),
    () => document.removeEventListener('visibilitychange', onHidden),
    () => window.removeEventListener('message', onMessage),
    () => clearTimeout(linkTimer),
  ];
  onDestroy(() => stop.forEach((end) => end()));

  async function reloadSaved() {
    reloading = true;
    await Promise.race([
      saver.flush(),
      new Promise((resolve) => setTimeout(resolve, RELOAD_WAIT_MS)),
    ]);
    reload();
  }
</script>

<!-- `sandbox` stays before `src`. -->
<iframe
  bind:this={frame}
  class="relic-frame"
  sandbox={view.sandbox}
  referrerpolicy="no-referrer"
  title={view.title}
  src={view.document}
></iframe>

<div class="viewer-notices">
  {#if signedOut && view.device}
    <Alert variant="warn" title="This device can no longer open this page" role="status">
      <p>
        What you change here isn’t saved. Ask for a new link to this page and open it in this
        browser, and it will be. Keep this page open.
      </p>
    </Alert>
  {:else if signedOut}
    <Alert variant="warn" title="You are signed out" role="status">
      <p>What you change here isn’t saved until you sign in again. Keep this page open.</p>
      <div class="viewer-actions">
        <Button variant="primary" href={view.sign_in} target="_blank" rel="noopener">Sign in</Button
        >
      </div>
    </Alert>
  {:else if saved !== 'saved'}
    <Alert variant="warn" title="Not saved" role="status">
      {#if saved === 'full'}
        This page has more to save than there is room for.
      {:else}
        Istota keeps trying while this page is open.
      {/if}
    </Alert>
  {/if}

  {#if updated}
    <Alert variant="info" title="Updated" role="status">
      <p>There is a newer version of this page.</p>
      <div class="viewer-actions">
        <Button variant="primary" onclick={reloadSaved} disabled={reloading}>Reload</Button>
        <Button variant="secondary" onclick={() => (putOff = version)}>Later</Button>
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

<style>
  .relic-frame {
    position: fixed;
    inset: 0;
    width: 100%;
    height: 100%;
    border: 0;
    /* What a browser puts behind a page of its own that sets no background.
       design-lint-allow-begin: the page's canvas, not the app's */
    background: white;
    /* design-lint-allow-end */
  }

  .viewer-notices {
    position: fixed;
    z-index: var(--z-notice);
    left: max(var(--space-3), var(--safe-left));
    right: max(var(--space-3), var(--safe-right));
    bottom: max(var(--space-3), var(--safe-bottom));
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
    font-size: var(--text-xs);
  }

  .viewer-actions {
    display: flex;
    gap: var(--space-2);
  }

  .viewer-actions > :global(*) {
    flex: 1;
  }
</style>
