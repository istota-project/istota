<script lang="ts">
  import { tick, untrack } from 'svelte';
  import { FileText, Play, Star, ExternalLink } from '@lucide/svelte';
  import { Icon, Modal, IconButton, Timestamp } from '@minot/ui';
  import ReadingBody from '$lib/components/reading/ReadingBody.svelte';
  import MediaPreview from '$lib/components/viewer/MediaPreview.svelte';
  import type { FeedEntry } from '$lib/api';
  import { updateEntryStarred } from '$lib/api';
  import { fileKind, inlineMedia, linkUrl, playerUrl, providerLabel } from '$lib/feeds/embed';
  import { withFootnotes } from '$lib/feeds/footnotes';
  import { reading } from '$lib/reading/preferences.svelte';
  import { bodyText, isPicturePost, postTitle, titleRepeatsBody } from '$lib/feeds/title';
  import { isEditableTarget } from '@minot/ui/ui/editableTarget';
  import { notifyError } from '@minot/ui/stores/notices';
  import { latest } from '@minot/ui/ui/latest';

  let {
    entries = [],
    index = null,
    hasMore = false,
    onClose,
    onView,
    onStarToggle,
    onImageClick,
    onNeedMore,
    onSelect,
  }: {
    entries?: FeedEntry[];
    index?: number | null;
    /** Whether the current view has more entries to page in (server-side). */
    hasMore?: boolean;
    onClose: () => void;
    onView?: (id: number) => void;
    onStarToggle?: (id: number, starred: boolean) => void;
    onImageClick?: (images: string[], idx: number) => void;
    /** Ask the page to load the next batch of the current view. Resolves
     *  once entries have grown (or there's nothing more). */
    onNeedMore?: () => Promise<void>;
    /** The arrows moved to another post. */
    onSelect?: (id: number) => void;
  } = $props();

  let current = $state<number | null>(null);
  const pageLoads = latest();
  let loadingMore = $state(false);

  // The column, 40px beside it and the border, within the window.
  const dialogWidth = $derived(
    reading.current.width === 'full'
      ? '100vw'
      : // design-lint-allow: a reading preference, set on the document root.
        'calc(var(--reading-width, 40rem) + 2 * 40px + 2px)',
  );

  $effect(() => {
    current = index;
  });

  const entry = $derived(
    current !== null && current >= 0 && current < entries.length ? entries[current] : null,
  );
  const hasPrev = $derived(current !== null && current > 0);
  // Next exists if there's another loaded entry, or the current view can page
  // in more (arrows span the whole view, not just the loaded slice).
  const hasNext = $derived(
    current !== null && (current < entries.length - 1 || (hasMore && !!onNeedMore)),
  );
  const permalink = $derived(entry ? linkUrl(entry.url) || linkUrl(entry.feed.site_url) : '');
  const hasImages = $derived(!!entry && entry.images.length > 0);
  // The whole caption is below, so a title cut out of it is left out.
  const title = $derived.by(() => {
    if (!entry) return '';
    const own = postTitle(entry);
    return titleRepeatsBody(own, bodyText(entry.content)) ? '' : own;
  });

  // Same media reasoning as FeedCard, one click further in: an Are.na Embed
  // block's hero plays rather than zooming, and an Attachment's cover opens
  // the file rather than zooming page 1 as a picture. `playerUrl` is an
  // allowlist and returns null for anything it can't vouch for, in which case
  // this degrades to the ordinary lightbox hero and the body's "Watch on …"
  // link is the way out. Nothing is guessed into an iframe src.
  const player = $derived(entry ? playerUrl(entry.embed_url) : null);
  const providerName = $derived(entry ? providerLabel(entry.embed_url) : '');
  const playLabel = $derived(`Play video${providerName ? ` on ${providerName}` : ''}`);
  // A media file we play ourselves — same reasoning as FeedCard, one click
  // further in. `inlineMedia` re-parses the URL and returns null for anything
  // it can't put in a src, so this degrades to the ordinary hero rather than
  // guessing an element around an unknown URL (ISSUE-356).
  const media = $derived(player ? null : inlineMedia(entry?.media_url, entry?.media_type));
  // A lone still that came with the clip is its poster, not a hero beside it.
  // Several are a gallery and stay one — consuming the first would drop the
  // rest, and the reader is the one place a picture could still be recovered.
  // A still that is itself playable is refused, so a pre-v7 binary's re-filed
  // mp4 cannot come back as a poster.
  const mediaPoster = $derived(
    media?.kind === 'video' && entry?.images.length === 1 && !inlineMedia(entry.images[0])
      ? entry.images[0]
      : undefined,
  );
  // Images the player did not consume, rendered under it as ordinary heroes.
  const mediaImages = $derived(media && !mediaPoster && entry ? entry.images : []);
  const documentUrl = $derived(!player && !media ? linkUrl(entry?.file_url) : '');
  const documentKind = $derived(fileKind(documentUrl));

  // A post that is its pictures leads with them, as large as the panel allows,
  // and its title and caption follow. An article leads with its title.
  const picturePost = $derived(
    !!entry && !player && !media && !documentUrl && isPicturePost(entry),
  );

  // Keyed on the entry rather than a bare boolean, so paging to the next post
  // can't leave a previous video's frame mounted over it.
  let playingId = $state<number | null>(null);
  const playing = $derived(!!entry && playingId === entry.id);
  const playerSrc = $derived(player ? `${player}?autoplay=1` : '');

  // Autoplay only ever follows an explicit click, never landing on the entry.
  function play(e: MouseEvent) {
    e.stopPropagation();
    e.preventDefault();
    if (entry) playingId = entry.id;
  }

  // Only a new selection marks the entry viewed or invalidates pagination.
  // Star/status mutations and appended pages keep the article in place.
  const entryId = $derived(entry?.id ?? null);
  $effect(() => {
    const id = entryId;
    pageLoads.invalidate();
    loadingMore = false;
    playingId = null;
    if (id !== null) untrack(() => onView?.(id));
    return () => {
      pageLoads.invalidate();
    };
  });

  function close() {
    pageLoads.invalidate();
    current = null;
    onClose();
  }

  // Sanitized article HTML may contain its own native players.
  function articleMedia(node: HTMLElement) {
    return {
      destroy() {
        for (const media of node.querySelectorAll('audio, video')) {
          const player = media as HTMLMediaElement;
          player.pause();
          player.removeAttribute('src');
          for (const source of player.querySelectorAll('source')) source.removeAttribute('src');
          player.load();
        }
      },
    };
  }

  function moveTo(index: number) {
    current = index;
    onSelect?.(entries[index].id);
  }

  function prev(e?: Event) {
    e?.stopPropagation();
    if (hasPrev && current !== null) moveTo(current - 1);
  }

  async function next(e?: Event) {
    e?.stopPropagation();
    if (current === null || loadingMore) return;
    if (current < entries.length - 1) {
      moveTo(current + 1);
      return;
    }
    // At the loaded boundary: pull the next page of the current view, then
    // advance if it grew. Respects the active filter (feed/category/unread/
    // starred) because the page loads with those same params.
    if (hasMore && onNeedMore) {
      const isCurrent = pageLoads.next();
      const targetId = entryId;
      const targetIndex = current;
      loadingMore = true;
      try {
        const before = entries.length;
        await onNeedMore();
        await tick();
        if (
          isCurrent() &&
          entryId === targetId &&
          current === targetIndex &&
          entries.length > before
        ) {
          moveTo(targetIndex + 1);
        }
      } catch {
        // The page owns load failure reporting. Leave the article and retry available.
      } finally {
        if (isCurrent()) loadingMore = false;
      }
    }
  }

  // Focus opens on the post rather than on an arrow or the star, so Space and
  // the up and down keys scroll it.
  let readerEl: HTMLElement | undefined = $state();
  function focusPost(e: Event) {
    if (!readerEl) return;
    e.preventDefault();
    readerEl.focus({ preventScroll: true });
  }

  function handleKeydown(e: KeyboardEvent) {
    if (!entry || e.metaKey || e.ctrlKey || e.altKey || e.shiftKey || e.repeat) return;
    if (isEditableTarget(e) || !readerEl || !(e.target instanceof Element)) return;
    // Not from the image zoom or a dialog above the reader.
    if (!e.target.closest('[role="dialog"]')?.contains(readerEl)) return;
    if (e.key === 'f') void toggleStar();
    else if (e.key === 'o' && permalink) window.open(permalink, '_blank', 'noopener,noreferrer');
    else return;
    e.preventDefault();
  }

  async function toggleStar(e?: MouseEvent) {
    e?.stopPropagation();
    if (!entry) return;
    const target = entry;
    const nextStarred = !target.starred;
    target.starred = nextStarred;
    try {
      await updateEntryStarred(target.id, nextStarred);
      onStarToggle?.(target.id, nextStarred);
    } catch {
      target.starred = !nextStarred;
      notifyError("Couldn't update star.");
    }
  }

  const DATE_OPTIONS = {
    locale: 'en-US',
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  } as const;
</script>

<svelte:window onkeydown={handleKeydown} />

{#snippet heading()}
  {#if entry && title}
    <h1 class="reader-title">
      {#if permalink}
        <a class="link-quiet" href={permalink} target="_blank" rel="noopener">{title}</a>
      {:else}{title}{/if}
    </h1>
  {/if}
{/snippet}

{#snippet heroImages(images: string[])}
  <div class="reader-hero" class:multi={images.length > 1}>
    {#each images as img, i}
      <button
        type="button"
        class="hero-img"
        aria-label="View image"
        onclick={() => onImageClick?.(images, i)}
      >
        <img src={img} alt={entry?.title || ''} />
      </button>
    {/each}
  </div>
{/snippet}

{#if entry}
  <Modal
    open={true}
    variant="viewer"
    width={dialogWidth}
    title={entry.feed.title || 'Feed entry'}
    bodyKey={entry.id}
    onOpenAutoFocus={focusPost}
    onOpenChange={(open) => {
      if (!open) close();
    }}
    navigation={{
      previousLabel: 'Previous post',
      nextLabel: 'Next post',
      canPrevious: hasPrev,
      canNext: hasNext,
      busy: loadingMore,
      onPrevious: prev,
      onNext: next,
    }}
  >
    {#snippet metadata()}
      {#if entry?.sender}{entry.sender} ·{/if}
      <Timestamp value={entry.published_at} options={DATE_OPTIONS} />
    {/snippet}
    {#snippet actions()}
      <span class="reader-star" class:starred={entry.starred}>
        <IconButton
          label={entry.starred ? 'Unstar' : 'Star'}
          title={entry.starred ? 'Unstar' : 'Star'}
          onclick={toggleStar}
        >
          <Icon icon={Star} size="md" fill={entry.starred ? 'currentColor' : 'none'} />
        </IconButton>
      </span>
      {#if permalink}
        <IconButton
          label="Open original"
          title="Open original"
          icon={ExternalLink}
          href={permalink}
          target="_blank"
          rel="noopener"
        />
      {/if}
    {/snippet}
    <!-- Outside the key, so the focus it holds survives a move to another post. -->
    <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
    <div class="reader" tabindex="-1" bind:this={readerEl}>
      {#key entry.id}
        <article class:picture-post={picturePost}>
          {#if !picturePost}{@render heading()}{/if}

          {#if player}
            <div class="reader-hero">
              {#if playing}
                <div class="reader-player">
                  <iframe
                    src={playerSrc}
                    title={entry.title || 'Embedded video'}
                    allow="autoplay; fullscreen; picture-in-picture; encrypted-media"
                    sandbox="allow-scripts allow-same-origin allow-presentation allow-popups allow-popups-to-escape-sandbox"
                    referrerpolicy="strict-origin-when-cross-origin"
                    loading="lazy"
                    allowfullscreen
                  ></iframe>
                </div>
              {:else}
                <button
                  type="button"
                  class="reader-video"
                  class:no-poster={!hasImages}
                  onclick={play}
                  aria-label={playLabel}
                >
                  {#if hasImages}
                    <img src={entry.images[0]} alt={entry.title || ''} loading="lazy" />
                  {/if}
                  <span class="play-badge"><Play size={32} fill="currentColor" /></span>
                </button>
              {/if}
            </div>
          {:else if media}
            <div class="reader-hero">
              <MediaPreview
                kind={media.kind}
                url={media.url}
                poster={mediaPoster}
                failureMessage={permalink
                  ? 'Your browser could not play this media. Open the original to try it there.'
                  : 'Your browser could not play this media.'}
              />
            </div>
            {#if mediaImages.length > 0}
              <!-- Stills the player did not take as its poster. The reader is the
                 last place these could be seen, so they are drawn rather than
                 dropped. -->
              {@render heroImages(mediaImages)}
            {/if}
          {:else if documentUrl}
            <div class="reader-hero">
              <!-- A real <a>, so middle-click and copy-link keep working. -->
              <a
                class="reader-document"
                class:no-cover={!hasImages}
                href={documentUrl}
                target="_blank"
                rel="noopener noreferrer"
                aria-label={`Open ${documentKind}: ${entry.title || 'attached document'}`}
              >
                {#if hasImages}
                  <img src={entry.images[0]} alt={entry.title || ''} loading="lazy" />
                {:else}
                  <FileText size={40} aria-hidden="true" />
                {/if}
                <span class="doc-badge">{documentKind}</span>
              </a>
            </div>
          {:else if entry.images.length > 0}
            {@render heroImages(entry.images)}
          {/if}

          {#if picturePost}{@render heading()}{/if}

          {#if (entry.duplicate_image_count ?? 0) > 0}
            <p class="repeat-note">
              {entry.duplicate_image_count} image{entry.duplicate_image_count > 1 ? 's' : ''} hidden —
              already shown by a more recent post.
            </p>
          {/if}

          {#if entry.content}
            <div class="reader-content">
              <ReadingBody html={withFootnotes(entry.content, entry.id)} media={articleMedia} />
            </div>
          {/if}
        </article>
      {/key}
    </div>
  </Modal>
{/if}

<style>
  /* Not inline, where the line's descent puts the star above its neighbours. */
  .reader-star {
    display: flex;
  }
  .reader-star.starred :global(button) {
    color: var(--accent-amber);
  }
  /* iOS keeps :hover on a tapped button, which left an unstarred post amber. */
  @media (hover: hover) {
    .reader-star :global(button:hover) {
      color: var(--accent-amber);
    }
  }

  .reader {
    outline: none;
  }

  /* 40px beside the text at every width above the viewer's phone step, the body's
     own padding included; the column narrows, not the margin. The panel's
     `width` above is the column, both margins and the border. */
  @media (min-width: 641px) {
    .reader {
      padding-inline: calc(40px - var(--space-3));
    }
  }

  /* One column, the width of the list view's, pictures included. */
  article {
    /* What the panel leaves a picture once its header, the page's margins and
       a line of caption are taken off, so a portrait one is seen whole. */
    --reader-media-max: max(16rem, calc(100dvh - 12rem - var(--safe-top) - var(--safe-bottom)));
    /* design-lint-allow: a reading preference, set on the document root. */
    max-width: var(--reading-width, 40rem);
    margin-inline: auto;
    padding-block: var(--space-3) var(--space-4);
  }

  /* Grows with the text, or the first heading under it would pass it. */
  .reader-title {
    font-family: var(--reading-font, inherit);
    /* design-lint-allow: a reading preference, set on the document root. */
    font-size: calc(var(--text-xl) * var(--reading-size, 1));
    line-height: var(--leading-tight);
    margin: 0 0 var(--space-4);
    color: var(--text-primary);
    text-wrap: balance;
    overflow-wrap: anywhere;
  }
  .picture-post .reader-title {
    /* design-lint-allow: a reading preference, set on the document root. */
    font-size: calc(var(--text-base) * var(--reading-size, 1));
    line-height: var(--leading-snug);
    margin-bottom: var(--space-2);
    text-wrap: wrap;
  }

  .reader-hero {
    margin: 0 0 var(--space-4);
    display: grid;
    gap: var(--space-2);
  }
  .picture-post .reader-hero {
    margin-bottom: var(--space-3);
  }

  .reader-hero.multi {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    align-items: center;
  }
  .reader-hero.multi .hero-img:last-child:nth-child(odd) {
    grid-column: 1 / -1;
  }

  /* The button is the picture's own size: no letterbox, and a small picture is
     not blown up to the column. */
  .hero-img {
    justify-self: center;
    max-width: 100%;
    border: none;
    padding: 0;
    background: none;
    cursor: zoom-in;
    border-radius: var(--radius-card);
    overflow: hidden;
  }

  .hero-img img,
  .reader-document img {
    display: block;
    width: auto;
    height: auto;
    max-width: 100%;
    max-height: var(--reader-media-max);
  }

  /* Media heroes. Same visual language as the grid's .card-video /
	   .card-document (see routes/feeds/+page.svelte) — the difference is the
	   corner radius, which is rounded on all four here because the reader's
	   hero floats inside the panel rather than capping a card. */
  .reader-video,
  .reader-document {
    position: relative;
    display: grid;
    justify-items: center;
    border: none;
    padding: 0;
    /* design-lint-allow: fixed chrome — letterbox behind media of unknown
       aspect ratio; stays dark in both themes so the image reads as the
       lit surface. */
    background: #0e0e0e;
    border-radius: var(--radius-card);
    overflow: hidden;
    cursor: pointer;
    text-decoration: none;
  }

  .reader-video img {
    display: block;
    width: 100%;
    max-height: var(--reader-media-max);
    object-fit: contain;
  }

  /* A block that carried no thumbnail / cover page still needs a target;
	   without one it would collapse to zero height. */
  .reader-video.no-poster,
  .reader-document.no-cover {
    min-height: 180px;
    align-content: center;
    color: var(--text-muted);
  }

  .reader-video .play-badge {
    position: absolute;
    top: 50%;
    left: 50%;
    transform: translate(-50%, -50%);
    display: flex;
    align-items: center;
    justify-content: center;
    width: 64px;
    height: 64px;
    border-radius: var(--radius-round);
    /* design-lint-allow-begin: fixed chrome — a dark scrim over media, so both
       the scrim and the glyph on it are fixed in both themes. */
    background: rgb(0 0 0 / 0.6);
    color: #fff;
    /* design-lint-allow-end */
    /* A triangle's optical centre sits left of its bounding box's. */
    padding-left: 5px;
    transition: background var(--transition-fast);
    pointer-events: none;
  }

  .reader-video:hover .play-badge {
    /* design-lint-allow: fixed chrome — the scrim above, one step darker. */
    background: rgb(0 0 0 / 0.8);
  }

  .reader-document .doc-badge {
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
  }

  .reader-player {
    width: 100%;
    aspect-ratio: 16 / 9;
    /* design-lint-allow: fixed chrome — letterbox behind media of unknown
       aspect ratio; stays dark in both themes so the image reads as the
       lit surface. */
    background: #000;
    border-radius: var(--radius-card);
    overflow: hidden;
  }

  .reader-player iframe {
    width: 100%;
    height: 100%;
    border: 0;
    display: block;
  }

  .repeat-note {
    margin: 0 0 var(--space-4);
    font-size: var(--text-sm);
    color: var(--text-dim);
    font-style: italic;
  }

  .reader-content {
    --reading-heading: var(--text-lg);
    --reading-media-max: var(--reader-media-max);
    color: var(--text-reading);
  }
</style>
