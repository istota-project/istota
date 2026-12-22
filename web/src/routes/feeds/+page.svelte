<script lang="ts">
  import { invalidateNavUnreadCounts } from '$lib/stores/navUnread';
  import {
    CardGrid,
    ConfirmDialog,
    EmptyState,
    LoadMore,
    LoadState,
    getShellScrollRoot,
  } from '@minot/ui';
  import { onMount, onDestroy, tick } from 'svelte';
  import {
    getFeeds,
    getFeedEntry,
    markAsRead,
    updateEntriesStatus,
    updateEntryStarred,
    type FeedEntry,
  } from '$lib/api';
  import {
    feedsRefreshNonce,
    refreshFeedCounts,
    selectedFeedId,
    selectedCategoryId,
    showImages,
    showStarred,
    showText,
    showUnseen,
    sortBy,
    viewMode,
  } from '$lib/stores/feeds';
  import FeedCard from '$lib/components/FeedCard.svelte';
  import FeedReader from '$lib/components/FeedReader.svelte';
  import Lightbox from '$lib/components/Lightbox.svelte';
  import { notifyError } from '@minot/ui/stores/notices';
  import { isEditableTarget } from '@minot/ui/ui/editableTarget';
  import { latest } from '@minot/ui/ui/latest';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { createUrlSelection } from '$lib/navigation/urlSelection.svelte';

  const getScrollRoot = getShellScrollRoot();

  const PAGE_SIZE = 50;

  let entries: FeedEntry[] = $state([]);
  let total = $state(0);
  let loading = $state(true);
  let loadingMore = $state(false);
  let error = $state('');
  let hasMore = $state(true);
  const entryLoads = latest();

  // Watch for unseen toggle — reload with/without server-side status filter
  let prevSu = false;
  $effect(() => {
    if ($showUnseen !== prevSu) {
      loadEntries($selectedFeedId);
    }
    prevSu = $showUnseen;
  });

  // Reload when the user enters / leaves the Starred view.
  let prevStarred = false;
  $effect(() => {
    if ($showStarred !== prevStarred) {
      loadEntries($selectedFeedId);
    }
    prevStarred = $showStarred;
  });

  // Bumped by toolbar (mark-all) and similar bulk ops; force a reload.
  let prevNonce = 0;
  $effect(() => {
    if ($feedsRefreshNonce !== prevNonce) {
      loadEntries($selectedFeedId);
    }
    prevNonce = $feedsRefreshNonce;
  });

  // Sort toggle: server-side order needs a reload to take effect.
  let prevSort: typeof $sortBy = $sortBy;
  $effect(() => {
    if ($sortBy !== prevSort) {
      loadEntries($selectedFeedId);
    }
    prevSort = $sortBy;
  });

  // View-mode toggle: keep the topmost visible card pinned across grid/list
  // switches. Capture before the class flips (effect.pre), restore after the
  // next render tick.
  let prevView: typeof $viewMode = $viewMode;
  $effect.pre(() => {
    const next = $viewMode;
    if (next === prevView) return;
    prevView = next;

    const root = getScrollRoot?.();
    if (!root) return;

    const rootTop = root.getBoundingClientRect().top;
    const slots = root.querySelectorAll<HTMLElement>('.card-slot[data-entry-id]');
    let anchorId: string | null = null;
    for (const slot of slots) {
      const card = slot.firstElementChild as HTMLElement | null;
      if (!card) continue;
      // First card whose bottom is past the viewport top is the topmost
      // visible one.
      if (card.getBoundingClientRect().bottom > rootTop + 1) {
        anchorId = slot.dataset.entryId ?? null;
        break;
      }
    }
    if (!anchorId) return;

    tick().then(() => {
      const slot = root.querySelector<HTMLElement>(`.card-slot[data-entry-id="${anchorId}"]`);
      const card = slot?.firstElementChild as HTMLElement | null;
      if (!card) return;
      const rootRect = root.getBoundingClientRect();
      const cardRect = card.getBoundingClientRect();
      root.scrollTop += cardRect.top - rootRect.top;
    });
  });

  // Lightbox
  let lightboxImages = $state<string[]>([]);
  let lightboxIndex = $state<number | null>(null);

  // Reader overlay — index into entries of the open post (null = closed).
  let readerIndex = $state<number | null>(null);

  // An older search hit stays outside the paged list and its filters.
  let detachedEntry: FeedEntry | null = $state(null);
  let entryReady = $state(false);
  const detachedLoads = latest();
  let destroyed = false;
  type EntrySelection = { id: number | null };
  async function applyEntry({ id }: EntrySelection) {
    const current = detachedLoads.next();
    detachedEntry = null;
    readerIndex = null;
    if (id === null) return;
    const index = entries.findIndex((entry) => entry.id === id);
    if (index >= 0) {
      readerIndex = index;
      return;
    }
    try {
      const entry = await getFeedEntry(id);
      if (current()) detachedEntry = entry;
    } catch {
      if (current()) notifyError("Couldn't open that feed entry.");
    }
  }
  const entrySel = createUrlSelection<EntrySelection>({
    key: 'feedEntry',
    params: ['entry'],
    // Entry is an event target, not a filter to reconcile while it loads.
    compareKeys: [],
    encode: ({ id }): Record<string, string> => (id === null ? {} : { entry: String(id) }),
    decode: ({ entry }) => {
      if (!entry) return { id: null };
      const id = Number(entry);
      return Number.isSafeInteger(id) && id > 0 ? { id } : null;
    },
    read: () =>
      entryReady
        ? {
            id:
              detachedEntry?.id ??
              (readerIndex === null ? null : (entries[readerIndex]?.id ?? null)),
          }
        : null,
    apply: applyEntry,
  });
  entrySel.start();

  // Batch read queue
  const pendingReadIds = new Set<number>();
  let flushTimer: ReturnType<typeof setTimeout> | null = null;
  let flushMaxTimer: ReturnType<typeof setTimeout> | null = null;

  function flushPending() {
    if (pendingReadIds.size === 0) return;
    const ids = [...pendingReadIds];
    pendingReadIds.clear();
    if (flushTimer) {
      clearTimeout(flushTimer);
      flushTimer = null;
    }
    if (flushMaxTimer) {
      clearTimeout(flushMaxTimer);
      flushMaxTimer = null;
    }
    updateEntriesStatus(ids, 'read')
      .then(() => {
        invalidateNavUnreadCounts();
        void refreshFeedCounts();
      })
      .catch(() => {});
  }

  function handleViewed(id: number) {
    const entry = detachedEntry?.id === id ? detachedEntry : entries.find((e) => e.id === id);
    if (entry && entry.status !== 'read') {
      entry.status = 'read';
    }
    pendingReadIds.add(id);
    if (flushTimer) clearTimeout(flushTimer);
    flushTimer = setTimeout(flushPending, 3000);
    if (!flushMaxTimer) {
      flushMaxTimer = setTimeout(flushPending, 10000);
    }
  }

  type PageOpts = {
    offset?: number;
    after?: { value: string; id: number };
    feedId?: number;
  };

  async function loadPage(opts: PageOpts) {
    const params: Record<string, string> = {
      limit: String(PAGE_SIZE),
      order: $sortBy === 'added' ? 'created_at' : 'published_at',
      direction: 'desc',
    };
    if (opts.feedId) params.feed_id = String(opts.feedId);
    if ($selectedCategoryId) params.category_id = String($selectedCategoryId);
    if ($showUnseen) params.status = 'unread';
    if ($showStarred) params.starred = '1';
    if (opts.after) {
      params.after_value = opts.after.value;
      params.after_id = String(opts.after.id);
      params.offset = '0';
    } else {
      params.offset = String(opts.offset ?? 0);
    }
    return await getFeeds(params);
  }

  async function loadEntries(feedId: number) {
    const current = entryLoads.next();
    loadingMore = false;
    loading = true;
    error = '';
    try {
      const data = await loadPage({ offset: 0, feedId });
      if (!current()) return;
      entries = data.entries;
      total = data.total;
      hasMore = entries.length < total;
    } catch {
      if (current()) error = 'Failed to load feeds';
    } finally {
      if (current()) loading = false;
    }
    // A stale response must not scroll the new selection.
    if (current()) getScrollRoot?.()?.scrollTo(0, 0);
  }

  async function loadMore() {
    if (loading || loadingMore || !hasMore) return;
    const current = entryLoads.peek();
    loadingMore = true;
    try {
      // Under the unread filter, offset is unstable: cards get marked read
      // mid-scroll, shrinking the server's unread pool and shifting offsets.
      // Page from the last card shown, by its exact sort value and id: a
      // whole-second cursor could not get past 50 entries sharing a second,
      // which one poll stamps on everything it stores (ISSUE-1108).
      let opts: PageOpts;
      if ($showUnseen && entries.length > 0) {
        const last = entries[entries.length - 1];
        const value = $sortBy === 'added' ? last.created_at : last.published_at;
        if (!value) {
          hasMore = false;
          return;
        }
        opts = { after: { value, id: last.id }, feedId: $selectedFeedId };
      } else {
        opts = { offset: entries.length, feedId: $selectedFeedId };
      }

      const data = await loadPage(opts);
      if (!current()) return;
      if (data.entries.length === 0) {
        hasMore = false;
      } else {
        const seen = new Set(entries.map((e) => e.id));
        const fresh = data.entries.filter((e) => !seen.has(e.id));
        if (fresh.length === 0) {
          hasMore = false;
        } else {
          entries = [...entries, ...fresh];
          // Under cursor mode the API returns total-matching-filter,
          // which shrinks as we paginate; keep the initial total.
          if (!$showUnseen) total = data.total;
          hasMore = data.entries.length >= PAGE_SIZE;
        }
      }
    } catch {
      if (!current()) return;
      notifyError('Failed to load more feeds.');
      // Keep Next retryable, but do not immediately ask again for a failed page.
      return false;
    } finally {
      if (current()) loadingMore = false;
    }
  }

  // Reload when the selected scope (feed or category) changes. Tracked
  // together so switching straight from a feed to a category — which clears
  // one store and sets the other in the same tick — reloads once, not twice.
  let prevScope: { feed: number; cat: number } | null = null;
  $effect(() => {
    const feed = $selectedFeedId;
    const cat = $selectedCategoryId;
    if (prevScope !== null && (feed !== prevScope.feed || cat !== prevScope.cat)) {
      loadEntries(feed);
    }
    prevScope = { feed, cat };
  });

  onMount(async () => {
    await loadEntries($selectedFeedId);
    if (destroyed) return;
    entryReady = true;
    const target = entrySel.current();
    if (target) void applyEntry(target);
  });

  onDestroy(() => {
    destroyed = true;
    entryLoads.dispose();
    detachedLoads.dispose();
    if (flushTimer) clearTimeout(flushTimer);
    if (flushMaxTimer) clearTimeout(flushMaxTimer);
    flushPending();
  });

  $effect(() => {
    window.addEventListener('keydown', handleKeydown);
    return () => window.removeEventListener('keydown', handleKeydown);
  });

  function handleStarToggle(id: number, starred: boolean) {
    if (detachedEntry?.id === id) detachedEntry = { ...detachedEntry, starred };
    const idx = entries.findIndex((e) => e.id === id);
    if (idx >= 0) {
      entries[idx] = { ...entries[idx], starred };
      // In starred-only view, drop the entry once it's unstarred so it
      // disappears immediately like the unread filter does.
      if ($showStarred && !starred) {
        entries = entries.filter((e) => e.id !== id);
        total = Math.max(0, total - 1);
      }
    }
  }

  // FeedCard and FeedReader call back only once the server has the write.
  function handleStarConfirmed(id: number, starred: boolean) {
    handleStarToggle(id, starred);
    void refreshFeedCounts();
  }

  const markReadTarget = createConfirm<{ label: string; run: () => Promise<unknown> }>();

  // What Shift+A would mark, fixed when it is asked: nothing newer than the
  // newest entry on screen.
  function askMarkRead() {
    // Until the chosen view has loaded, the cards are still the last one's.
    if (loading || error || entries.length === 0) return;
    if ($showStarred) {
      // mark-as-read has no starred scope, and `all` below the newest
      // starred id would reach every feed, so send the cards on screen.
      const ids = entries.filter((x) => x.status !== 'read').map((x) => x.id);
      if (ids.length === 0) return;
      markReadTarget.ask({
        label: 'the starred posts on this page',
        run: () => updateEntriesStatus(ids, 'read'),
      });
      return;
    }
    const before_id = Math.max(...entries.map((x) => x.id));
    const { feed } = entries[0];
    if ($selectedFeedId) {
      const id = $selectedFeedId;
      markReadTarget.ask({
        label: feed.title || 'this feed',
        run: () => markAsRead('feed', { id, before_id }),
      });
    } else if ($selectedCategoryId) {
      const id = $selectedCategoryId;
      markReadTarget.ask({
        label: feed.category?.title || 'this category',
        run: () => markAsRead('category', { id, before_id }),
      });
    } else {
      markReadTarget.ask({ label: 'every feed', run: () => markAsRead('all', { before_id }) });
    }
  }

  async function performMarkRead() {
    const target = markReadTarget.target;
    if (!target) return;
    try {
      await target.run();
      invalidateNavUnreadCounts();
      void refreshFeedCounts();
      feedsRefreshNonce.update((n) => n + 1);
    } catch {
      notifyError("Couldn't mark these as read.");
    }
  }

  // Keyboard shortcut: A marks every visible entry read, in the scope the list
  // was loaded with (feed, category, Starred, else all), after asking.
  // f toggles star on the focused entry — left to Tranche B's full
  // shortcut layer; for now A is the highest-leverage one.
  async function handleKeydown(e: KeyboardEvent) {
    if (isEditableTarget(e)) return;
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === 'A' && e.shiftKey) {
      // The question would open under the reader, which stacks above dialogs.
      if (e.target instanceof Element && e.target.closest('[role="dialog"]')) return;
      e.preventDefault();
      askMarkRead();
      return;
    }
    if (e.key === 'f' && !e.shiftKey && focusedEntryId != null) {
      e.preventDefault();
      const target = entries.find((x) => x.id === focusedEntryId);
      if (!target) return;
      const next = !target.starred;
      handleStarToggle(target.id, next);
      try {
        await updateEntryStarred(target.id, next);
        void refreshFeedCounts();
      } catch {
        handleStarToggle(target.id, !next);
        notifyError("Couldn't update star.");
      }
    }
  }

  const emptyMessage = $derived(
    $showStarred ? 'No starred entries.' : $showUnseen ? 'No unread entries.' : 'No entries yet.',
  );

  // Track which card the cursor most recently entered so 'f' has a target.
  let focusedEntryId: number | null = $state(null);
</script>

<div class="feed-page card-pane">
  <LoadState {loading} {error} empty={entries.length === 0}>
    {#snippet emptyState()}
      <EmptyState>{emptyMessage}</EmptyState>
    {/snippet}
    <div
      class="feed-grid"
      class:list-view={$viewMode === 'list'}
      class:hide-images={!$showImages}
      class:hide-text={!$showText}
    >
      <CardGrid
        columns={$viewMode === 'list' ? 1 : 5}
        minAspectRatio={$viewMode === 'list' ? undefined : 1}
      >
        {#each entries as entry (entry.id)}
          <div
            class="card-slot"
            data-entry-id={entry.id}
            onmouseenter={() => (focusedEntryId = entry.id)}
            onfocusin={() => (focusedEntryId = entry.id)}
            role="presentation"
          >
            <FeedCard
              {entry}
              onImageClick={(imgs, idx) => {
                lightboxImages = imgs;
                lightboxIndex = idx;
              }}
              onViewed={handleViewed}
              onStarToggle={handleStarConfirmed}
              onOpen={() => entrySel.push({ id: entry.id })}
            />
          </div>
        {/each}
      </CardGrid>
    </div>

    <LoadMore auto onload={loadMore} {hasMore} loading={loadingMore} />
  </LoadState>
</div>

{#if !loading && !error && entries.length > 0}
  <div class="status-badge">{entries.length} / {total}</div>
{/if}

<FeedReader
  entries={detachedEntry ? [detachedEntry] : entries}
  index={detachedEntry ? 0 : readerIndex}
  hasMore={detachedEntry ? false : hasMore}
  onClose={() => entrySel.push({ id: null })}
  onView={handleViewed}
  onStarToggle={handleStarConfirmed}
  onNeedMore={async () => {
    await loadMore();
  }}
  onImageClick={(imgs, idx) => {
    lightboxImages = imgs;
    lightboxIndex = idx;
  }}
/>

<Lightbox images={lightboxImages} index={lightboxIndex} onClose={() => (lightboxIndex = null)} />

<ConfirmDialog
  bind:open={markReadTarget.open}
  title="Mark all as read"
  message={`Are you sure you want to mark all unread entries in ${markReadTarget.target?.label} as read? This can't be undone.`}
  confirmLabel="Mark all read"
  confirmVariant="primary"
  onConfirm={performMarkRead}
/>

<style>
  /* A growing column rather than a block with `min-height: 100%`: it fills the
	   pane the same way, and it is what lets the whole-pane states
	   (`.center-msg`, global) center themselves in it with `flex: 1`.
	   `flex-basis: auto` and no shrink, so a long grid still extends the scroll
	   area instead of being pinned to the viewport height. */
  .feed-page {
    display: flex;
    flex-direction: column;
    flex: 1 0 auto;
    /* Uncapped: the fourth and fifth columns need more than --card-pane-max. */
    max-width: none;
  }

  /* Grid layout */
  /* width: 100% because the auto margins shrink-wrap the column, and the grid
     inside is a size container, which gives it no content width to wrap. */
  .feed-grid.list-view {
    width: 100%;
    max-width: 640px;
    margin: 0 auto;
  }

  /* A box of its own, so the grid's minimum height lands on it and the card
     fills it; the card's overflow: hidden would otherwise clip at that height. */
  .feed-grid .card-slot {
    display: flex;
    flex-direction: column;
    min-width: 0;
  }

  /* Cards */
  .feed-grid :global(.card) {
    position: relative;
    background: var(--surface-card);
    border-radius: var(--radius-card);
    overflow: hidden;
    flex: 1 0 auto;
    /* Never shorter than the square the grid asks for on a wide column.
       design-lint-allow: CardGrid's column width, defined on its tracks rather than in app.css. */
    max-height: max(420px, var(--card-grid-track, 0px));
    display: flex;
    flex-direction: column;
  }

  .feed-grid :global(.card.openable) {
    cursor: pointer;
    transition:
      box-shadow var(--transition-fast),
      transform var(--transition-fast);
  }

  .feed-grid :global(.card.openable:hover) {
    box-shadow: 0 0 0 1px var(--border-default);
  }

  .feed-grid :global(.seen-pill) {
    position: absolute;
    top: 0.4rem;
    right: 0.4rem;
    font-size: var(--text-2xs);
    font-weight: var(--weight-semibold);
    letter-spacing: var(--tracking-caps);
    padding: 0.1rem var(--space-2);
    background: var(--scrim-pill-bg);
    color: var(--scrim-pill-fg);
    border-radius: var(--radius-sm);
    pointer-events: none;
    z-index: 2;
  }

  .feed-grid :global(.star-btn) {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 0;
    background: none;
    color: var(--text-dim);
    border: none;
    cursor: pointer;
    transition: color var(--transition-fast);
  }

  .feed-grid :global(.star-btn.starred),
  .feed-grid :global(.star-btn:hover) {
    color: var(--accent-amber);
  }

  .feed-grid.list-view :global(.card) {
    max-height: none;
  }

  /* Image cards */
  .feed-grid :global(.card-image) {
    display: flex;
    justify-content: center;
    cursor: zoom-in;
    border: none;
    padding: 0;
    /* design-lint-allow: fixed chrome — letterbox behind media of unknown
       aspect ratio; stays dark in both themes so the image reads as the
       lit surface. */
    background: #0e0e0e;
    width: 100%;
  }

  .feed-grid :global(.card-image img) {
    width: 100%;
    display: block;
    max-height: 360px;
    object-fit: contain;
    border-radius: var(--radius-card) var(--radius-card) 0 0;
  }

  /* Playable media (Are.na Embed blocks). The poster is a play surface, not
	   a lightbox trigger, so it overrides .card-image's zoom-in cursor. */
  .feed-grid :global(.card-video) {
    position: relative;
    cursor: pointer;
  }

  /* An embed whose block carried no thumbnail still gets a play target;
	   without a poster it would otherwise collapse to zero height. */
  .feed-grid :global(.card-video.no-poster) {
    min-height: 160px;
    align-items: center;
    border-radius: var(--radius-card) var(--radius-card) 0 0;
  }

  .feed-grid :global(.card-video .play-badge) {
    position: absolute;
    top: 50%;
    left: 50%;
    transform: translate(-50%, -50%);
    display: flex;
    align-items: center;
    justify-content: center;
    width: 56px;
    height: 56px;
    border-radius: var(--radius-round);
    /* design-lint-allow-begin: fixed chrome — a dark scrim over media, so both
       the scrim and the glyph on it are fixed in both themes. */
    background: rgb(0 0 0 / 0.6);
    color: #fff;
    /* design-lint-allow-end */
    /* Nudge the glyph off centre — a triangle's optical centre sits left
		   of its bounding box's. */
    padding-left: 4px;
    transition: background var(--transition-fast);
    pointer-events: none;
  }

  .feed-grid :global(.card-video:hover .play-badge) {
    /* design-lint-allow: fixed chrome — the scrim above, one step darker. */
    background: rgb(0 0 0 / 0.8);
  }

  .feed-grid :global(.card-player) {
    width: 100%;
    aspect-ratio: 16 / 9;
    /* design-lint-allow: fixed chrome — letterbox behind media of unknown
       aspect ratio; stays dark in both themes so the image reads as the
       lit surface. */
    background: #000;
    border-radius: var(--radius-card) var(--radius-card) 0 0;
    overflow: hidden;
  }

  .feed-grid :global(.card-player iframe) {
    width: 100%;
    height: 100%;
    border: 0;
    display: block;
  }

  /* A media file we play ourselves (a Mastodon attachment, a podcast
	   enclosure — ISSUE-356). Same letterbox as .card-image, and bounded the
	   same way: the element keeps its own aspect ratio and the stylesheet caps
	   it, so a portrait phone clip is not stretched into 16/9 and a 1080p one
	   does not run off the side. No aspect-ratio box like .card-player — that
	   exists because an iframe has no intrinsic size to work from, and a
	   <video> does. */
  .feed-grid :global(.card-media) {
    display: flex;
    justify-content: center;
    width: 100%;
    /* design-lint-allow: fixed chrome — letterbox behind media of unknown
       aspect ratio; stays dark in both themes so the clip reads as the
       lit surface. */
    background: #0e0e0e;
    border-radius: var(--radius-card) var(--radius-card) 0 0;
    overflow: hidden;
  }

  .feed-grid :global(.card-media video) {
    display: block;
    /* max-width, not width: a clip narrower than the card keeps its own size
		   rather than being upscaled into a blur. */
    max-width: 100%;
    max-height: 360px; /* matches .card-image img */
    height: auto;
  }

  /* An audio player has no picture to letterbox, so it sits on the card's own
	   surface at full width rather than in a dark box. */
  .feed-grid :global(.card-media.audio) {
    background: none;
    padding: var(--space-3);
  }

  .feed-grid :global(.card-media audio) {
    display: block;
    width: 100%;
  }

  /* Attached documents (Are.na Attachment blocks). The cover page links to
	   the file, so it takes a pointer rather than .card-image's zoom-in. */
  .feed-grid :global(.card-document) {
    position: relative;
    cursor: pointer;
    text-decoration: none;
  }

  /* No cover page: give the icon somewhere to sit rather than collapsing. */
  .feed-grid :global(.card-document.no-cover) {
    min-height: 120px;
    align-items: center;
    color: var(--text-muted);
    border-radius: var(--radius-card) var(--radius-card) 0 0;
  }

  .feed-grid :global(.card-document .doc-badge) {
    position: absolute;
    top: 0.5rem;
    right: 0.5rem;
    padding: 0.15rem var(--space-2);
    border-radius: var(--radius-sm);
    /* design-lint-allow-begin: fixed chrome — a dark scrim over media, so both
       the scrim and the glyph on it are fixed in both themes. */
    background: rgb(0 0 0 / 0.7);
    color: #fff;
    /* design-lint-allow-end */
    font-size: var(--text-xs);
    font-weight: var(--weight-semibold);
    letter-spacing: var(--tracking-caps);
    pointer-events: none;
  }

  /* Gallery — fixed-height grid so meta strip stays visible inside the
	   card's max-height budget. Cells use object-fit: cover instead of
	   per-image aspect-ratio to keep the gallery from dictating card height. */
  .feed-grid :global(.card-gallery) {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    grid-template-rows: repeat(2, 1fr);
    height: 320px;
    gap: 2px;
  }

  .feed-grid :global(.card-gallery.gallery-2) {
    grid-template-rows: 1fr;
  }

  .feed-grid :global(.card-gallery.gallery-3 .card-image:first-child) {
    grid-row: span 2;
  }

  .feed-grid :global(.card-gallery .card-image) {
    min-width: 0;
    min-height: 0;
    overflow: hidden;
  }

  .feed-grid :global(.card-gallery .card-image img) {
    width: 100%;
    height: 100%;
    aspect-ratio: auto;
    object-fit: cover;
    max-height: none;
    border-radius: 0;
  }

  .feed-grid :global(.card-gallery .card-image:first-child img) {
    border-radius: var(--radius-card) 0 0 0;
  }

  .feed-grid :global(.card-gallery .card-image:nth-child(2) img) {
    border-radius: 0 var(--radius-card) 0 0;
  }

  /* Gallery overflow */
  .feed-grid :global(.gallery-more) {
    position: relative;
  }

  .feed-grid :global(.gallery-count) {
    position: absolute;
    inset: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    /* design-lint-allow-begin: fixed chrome — a dark scrim over media, so both
       the scrim and the glyph on it are fixed in both themes. */
    background: rgba(0, 0, 0, 0.55);
    color: #fff;
    /* design-lint-allow-end */
    font-size: 1.2rem;
    font-weight: var(--weight-semibold);
    pointer-events: none;
  }

  /* Title overlay */
  .feed-grid :global(.card-title-overlay) {
    padding: var(--space-1) var(--space-2);
    background: var(--surface-overlay);
    font-size: var(--text-xs);
    color: var(--text-muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .feed-grid :global(.card-title-overlay a) {
    color: var(--text-muted);
    text-decoration: none;
  }
  .feed-grid :global(.card-title-overlay a:hover) {
    color: var(--text-secondary);
  }

  /* Card body */
  .feed-grid :global(.card-body) {
    flex: 1;
    min-height: 0;
    overflow: hidden;
  }

  .feed-grid :global(.card-body h3) {
    margin: 0;
    padding: var(--space-2) var(--space-3) var(--space-1);
    font-size: var(--text-base);
  }

  /* Excerpt — body copy is kept in lockstep with the reader popup's
	   .reader-content (line-height, paragraph rhythm, image/figure spacing) so a
	   post reads the same inline and expanded. The card's 0.5rem/0.75rem inset
	   is the shared one; FeedReader's .reader-body matches it. */
  .feed-grid :global(.excerpt) {
    margin: 0;
    padding: var(--space-2) var(--space-3);
    font-size: var(--text-base);
    line-height: var(--leading-relaxed);
    color: var(--text-secondary);
    word-break: break-word;
  }

  /* Link color comes from the shared `prose` contract in app.css. */
  .feed-grid :global(.excerpt p) {
    margin: 0 0 var(--space-3);
  }

  .feed-grid :global(.excerpt figure) {
    margin: 0.8rem 0;
  }

  /* Video needs the same bound as an image, and needs it stated: the sanitizer
	   strips width/height, so an unconstrained <video> lays out at the clip's
	   intrinsic size and runs off the side of the card. */
  .feed-grid :global(.excerpt img),
  .feed-grid :global(.excerpt video) {
    max-width: 100%;
    height: auto;
    border-radius: var(--radius-card);
    margin: var(--space-2) 0;
    display: block;
  }

  /* Images / Text display toggles — DESKTOP ONLY.

	   The header chips hide the pictures or the body copy across every card;
	   they never filter entries out of the feed. All of it is done here rather
	   than in FeedCard so that this one media query makes the whole feature
	   desktop-only: on a phone the rules don't apply, so both chips are moot and
	   everything shows. The chips themselves are hidden below the same
	   breakpoint (routes/feeds/+layout.svelte), which is the shell's own 768px.

	   Keep this query and the chips' `max-width: 768px` in step — if they drift,
	   a phone gets a control that does nothing, or loses one that does. */
  @media (min-width: 769px) {
    .feed-grid.hide-images :global(.card-image),
    .feed-grid.hide-images :global(.card-gallery),
    /* A video hero goes with the pictures for the same reason an inline clip
		   does, below: leaving it drawn makes the chip mean "some of the media".
		   The audio player stays — it draws nothing. */
    .feed-grid.hide-images :global(.card-media:not(.audio)) {
      display: none;
    }

    /* Body copy arrives as {@html}, so media inside it is only reachable from
		   CSS — without this an images-off view is still full of pictures.
		   Captions survive; an emptied figure loses its margin so it leaves no gap
		   behind. Video goes with them: the chip already hides the embed hero
		   (.card-video carries .card-image), so leaving an inline clip drawn
		   would make the toggle mean "some of the media". */
    .feed-grid.hide-images :global(.excerpt img),
    .feed-grid.hide-images :global(.excerpt picture),
    .feed-grid.hide-images :global(.excerpt video) {
      display: none;
    }

    .feed-grid.hide-images :global(.excerpt figure) {
      margin: 0;
    }

    /* A note about withheld repeat images is noise when no images are drawn. */
    .feed-grid.hide-images :global(.repeat-note) {
      display: none;
    }

    .feed-grid.hide-text :global(.excerpt) {
      display: none;
    }
  }

  /* Meta */
  .feed-grid :global(.meta) {
    display: flex;
    gap: var(--space-2);
    align-items: center;
    padding: var(--space-2) var(--space-3);
    font-size: var(--text-sm);
    color: var(--text-dim);
    border-top: 1px solid var(--border-subtle);
    margin-top: auto;
  }

  .feed-grid :global(.feed-name) {
    background: var(--surface-badge);
    padding: 0.1rem var(--space-2);
    border-radius: var(--radius-sm);
  }

  .feed-grid :global(.repeat-note) {
    font-size: var(--text-xs);
    opacity: 0.7;
    white-space: nowrap;
  }

  .feed-grid :global(.meta-link) {
    color: var(--text-dim);
    text-decoration: none;
    margin-left: auto;
  }

  .feed-grid :global(.meta-link:hover) {
    color: var(--text-secondary);
  }

  /* Status badge */
  .status-badge {
    position: fixed;
    bottom: max(0.75rem, var(--safe-bottom));
    right: max(0.75rem, var(--safe-right));
    font-size: var(--text-xs);
    color: var(--text-dim);
    background: var(--surface-overlay);
    padding: var(--space-1) var(--space-2);
    border-radius: var(--radius-sm);
    z-index: 5;
    pointer-events: none;
  }

  /* List view overrides */
  .feed-grid.list-view :global(.card-image img) {
    max-height: none;
    object-fit: cover;
    border-radius: 0;
  }

  .feed-grid.list-view :global(.card-gallery) {
    grid-template-columns: 1fr;
    grid-template-rows: auto;
    height: auto;
  }

  .feed-grid.list-view :global(.card-gallery.gallery-3 .card-image:first-child) {
    grid-row: auto;
  }

  .feed-grid.list-view :global(.card-gallery .card-image img) {
    aspect-ratio: auto;
    height: auto;
  }
  @media (pointer: coarse) {
    .feed-grid :global(.star-btn) {
      --touch-target-w: var(--touch-comfort);
      --touch-target-h: var(--touch-comfort);
      /* Padding clears the card's clipped footer edges. Extra end padding
         moves the hit centre inward; negative margins keep the glyph's inset. */
      padding: var(--space-2) var(--space-1);
      padding-inline-end: var(--space-3);
      margin-inline-end: calc(-1 * var(--space-2));
      margin-inline-start: calc(-1 * var(--space-1));
    }
  }
</style>
