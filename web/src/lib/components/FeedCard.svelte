<script lang="ts">
  import { Icon, IconButton, Timestamp } from '@minot/ui';
  import { Check, FileText, ImageOff, Maximize2, Play, Star } from '@lucide/svelte';
  import { base } from '$app/paths';
  import type { FeedEntry } from '$lib/api';
  import { updateEntryStarred } from '$lib/api';
  import { fileKind, inlineMedia, linkUrl, playerUrl, providerLabel } from '$lib/feeds/embed';
  import ReadingBody from '$lib/components/reading/ReadingBody.svelte';
  import { withFootnotes } from '$lib/feeds/footnotes';
  import { watchClipped } from '$lib/feeds/prose';
  import { bodyText, postTitle, titleRepeatsBody, titleStandsForBody } from '$lib/feeds/title';
  import { markReadDelay } from '$lib/stores/feeds';
  import { notifyError } from '@minot/ui/stores/notices';

  let {
    entry,
    onImageClick,
    onViewed,
    onStarToggle,
    onOpen,
    openOnClick = true,
  }: {
    entry: FeedEntry;
    /** Zoom a picture. Without it a click on one opens the post, as a click
     *  anywhere else on the card does. */
    onImageClick?: (images: string[], index: number) => void;
    onViewed?: (id: number) => void;
    onStarToggle?: (id: number, starred: boolean) => void;
    onOpen?: () => void;
    /** Off where the card shows the whole post: only the expand button opens it,
     *  and the text follows the reading preferences. */
    openOnClick?: boolean;
  } = $props();

  const cardOpen = $derived(openOnClick ? onOpen : undefined);

  // A card that is a preview can cut the notes off, so its references go nowhere.
  const body = $derived(openOnClick ? entry.content : withFootnotes(entry.content, entry.id));

  // Open the reader on a plain card click, but let the controls and links on
  // the card keep their own behaviour.
  function handleCardClick(e: MouseEvent) {
    if (!cardOpen) return;
    if ((e.target as HTMLElement).closest('a, button')) return;
    cardOpen();
  }

  function handleCardKey(e: KeyboardEvent) {
    if (!cardOpen || e.target !== e.currentTarget) return;
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      cardOpen();
    }
  }

  function handleImageClick(e: MouseEvent, images: string[], index: number) {
    e.stopPropagation();
    if (onImageClick) onImageClick(images, index);
    else onOpen?.();
  }

  async function toggleStar(e: MouseEvent) {
    e.stopPropagation();
    e.preventDefault();
    const next = !entry.starred;
    // Optimistic local update; the parent owns the entries array, so we
    // poke a callback so it can rebroadcast (e.g. exit a starred-only view).
    entry.starred = next;
    try {
      await updateEntryStarred(entry.id, next);
      onStarToggle?.(entry.id, next);
    } catch {
      // Roll back if the server rejected. The rollback is silent on its own —
      // the star simply springs back — so say why.
      entry.starred = !next;
      notifyError("Couldn't update star.");
    }
  }

  const maxGrid = 4;
  const feedSlug = $derived(entry.feed.title.toLowerCase().replace(/[^a-z0-9-]/g, '-'));
  const isImage = $derived(entry.images.length > 0);
  // Images the server withheld because a newer entry already showed them
  // (reblog of a picture you just scrolled past). Noted rather than silent,
  // so a card that lost all its images doesn't just look empty.
  const repeatCount = $derived(entry.duplicate_image_count ?? 0);
  const repeatLabel = $derived(
    `${repeatCount} image${repeatCount > 1 ? 's' : ''} hidden, already shown by a more recent post`,
  );
  const title = $derived(postTitle(entry));
  const repeatsTitle = $derived(titleRepeatsBody(title, bodyText(entry.content)));
  const captionOnly = $derived(titleStandsForBody(entry));
  let clipped = $state(false);
  const permalink = $derived(linkUrl(entry.url) || linkUrl(entry.feed.site_url));

  // Playable media (an Are.na Embed block). `playerUrl` is an allowlist over
  // known providers and returns null for anything it can't vouch for — the
  // card then behaves like any other entry and the body's "Watch on …" link
  // (written by the provider) is the way out. Nothing is guessed into an
  // iframe src.
  const player = $derived(playerUrl(entry.embed_url));
  const providerName = $derived(providerLabel(entry.embed_url));
  const playLabel = $derived(`Play video${providerName ? ` on ${providerName}` : ''}`);
  let playing = $state(false);

  // Autoplay is honest here: it only ever follows an explicit click on the
  // play control, never a page load.
  const playerSrc = $derived(player ? `${player}?autoplay=1` : '');

  // A media file we play ourselves — a Mastodon video attachment, a podcast
  // enclosure. `inlineMedia` re-parses the URL rather than trusting it and
  // returns null for anything it can't put in a <video>/<audio> src, in which
  // case the card falls back to whatever it would otherwise have shown.
  // Before ISSUE-356 this URL arrived in `entry.images` and painted an <img>
  // that never decodes. A provider embed still wins: it is the more specific
  // affordance, and it is the one an entry would carry deliberately.
  const media = $derived(player ? null : inlineMedia(entry.media_url, entry.media_type));
  // A lone still that came with the clip becomes its poster rather than a hero
  // of its own — one piece of media, shown once. Several stills are a gallery,
  // and consuming the first as a poster would silently drop the rest, so they
  // are left to render below the player instead. A still that is itself a
  // playable URL is refused: a downgrade to a pre-v7 binary re-files the clip
  // into `images`, and using it as the poster would put the mp4 back in an
  // `<img>`-shaped hole — the exact symptom this fixed.
  const mediaPoster = $derived(
    media && entry.images.length === 1 && !inlineMedia(entry.images[0])
      ? entry.images[0]
      : undefined,
  );
  // Images the player did not consume. Rendered under it, because a card that
  // quietly shows fewer pictures than the entry has is the bug one field over.
  const mediaImages = $derived(media && !mediaPoster ? entry.images : []);

  // An attached document (an Are.na Attachment — nearly always a PDF). Are.na
  // renders a cover page for one, so without this the card is indistinguishable
  // from a photo and its hero click zooms page 1 instead of opening the file.
  // A video wins if an entry somehow carries both, since playing is the more
  // specific affordance.
  const documentUrl = $derived(!player && !media ? linkUrl(entry.file_url) : '');
  const documentKind = $derived(fileKind(documentUrl));

  // Something is drawn above the text, so the title sits under it.
  const hasHero = $derived(!!player || !!media || !!documentUrl || isImage);

  // The card opens the reader on any click that isn't a link or a button, and
  // the media element is neither. Clicking a player means "play".
  function swallow(e: Event) {
    e.stopPropagation();
  }

  function play(e: MouseEvent) {
    // The hero is normally a lightbox trigger; for a video the click means
    // "play", so stop it before the card's own open handler sees it too.
    e.stopPropagation();
    e.preventDefault();
    playing = true;
  }

  // The Images / Text header chips are *display* toggles, not filters, and this
  // card deliberately knows nothing about them: it always renders its media and
  // body, and the grid hides them with CSS (the .hide-images / .hide-text rules
  // in routes/feeds/+page.svelte). That keeps the toggles desktop-only for free
  // — the rules live in a min-width media query, so on a phone they simply
  // don't apply and everything shows. Conditioning the markup here instead
  // would need JS viewport detection, which nothing else in this app does, and
  // would flash the wrong layout between prerender and hydration. It is also
  // the only way to reach images embedded in the body copy, which arrive as
  // {@html} and can't be conditioned in the template at all.

  const DATE_OPTIONS = { locale: 'en-US', month: 'short', day: 'numeric' } as const;

  // Seen at half the card or half the screen, whichever comes first: half of a
  // whole article in the list never fits on the screen at once.
  const VIEW_STEPS = Array.from({ length: 51 }, (_, step) => step / 100);
  function inView(e: IntersectionObserverEntry): boolean {
    const screen = e.rootBounds?.height ?? window.innerHeight;
    return (
      e.isIntersecting && (e.intersectionRatio >= 0.5 || e.intersectionRect.height >= screen / 2)
    );
  }

  function trackView(node: HTMLElement) {
    if (entry.status === 'read' || !onViewed) return;

    let timer: ReturnType<typeof setTimeout> | null = null;
    let done = false;

    const observer = new IntersectionObserver(
      (entries) => {
        const visible = inView(entries[entries.length - 1]);
        if (visible && (done || timer)) return;
        if (visible) {
          timer = setTimeout(() => {
            done = true;
            onViewed!(entry.id);
            observer.disconnect();
          }, $markReadDelay * 1000);
        } else if (timer) {
          clearTimeout(timer);
          timer = null;
        }
      },
      { threshold: VIEW_STEPS },
    );

    observer.observe(node);

    return {
      destroy() {
        if (timer) clearTimeout(timer);
        observer.disconnect();
      },
    };
  }
</script>

{#snippet gallery(images: string[])}
  {@const hidden = images.length - maxGrid}
  <div class="card-gallery gallery-{Math.min(images.length, maxGrid)}">
    {#each images.slice(0, maxGrid) as img, idx}
      {@const more = idx === maxGrid - 1 && hidden > 0}
      {@render picture(images, img, idx, more ? hidden + 1 : 0)}
    {/each}
  </div>
{/snippet}

<!-- Out of the tab order where it only opens the post: the card is already the
     stop for that. -->
{#snippet picture(images: string[], img: string, idx: number, more = 0)}
  <button
    type="button"
    class="card-image"
    class:zoomable={!!onImageClick}
    class:gallery-more={more > 0}
    tabindex={onImageClick ? undefined : -1}
    aria-label={onImageClick ? 'View image' : 'Open post'}
    onclick={(e) => handleImageClick(e, images, idx)}
  >
    <img src={img} alt={entry.title || ''} loading="lazy" />
    {#if more > 0}<span class="gallery-count">+{more}</span>{/if}
  </button>
{/snippet}

<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
<article
  class="card {hasHero ? 'image' : 'text'} feed-{feedSlug}"
  class:openable={!!cardOpen}
  class:repeats-title={repeatsTitle}
  class:caption-only={captionOnly}
  data-published={entry.published_at}
  data-added={entry.created_at}
  use:trackView
  onclick={handleCardClick}
  onkeydown={handleCardKey}
  role={cardOpen ? 'button' : undefined}
  tabindex={cardOpen ? 0 : undefined}
>
  {#if player}
    <!-- Playable media. The thumbnail is a play surface rather than a
         lightbox trigger, and the frame replaces it in place on click. -->
    {#if playing}
      <div class="card-player">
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
        class="card-image card-video"
        class:no-poster={!isImage}
        onclick={play}
        aria-label={playLabel}
      >
        {#if isImage}
          <img src={entry.images[0]} alt={entry.title || ''} loading="lazy" />
        {/if}
        <span class="play-badge"><Icon icon={Play} size="xl" fill="currentColor" /></span>
      </button>
    {/if}
  {:else if media}
    <!-- A media file we serve ourselves. No poster/play dance: the element is
         the player, `controls` is the play affordance, and `preload="metadata"`
         keeps a grid of cards from pulling whole clips down on scroll. No
         width or height attribute — the stylesheet bounds it, the same rule
         inline <video> in the body copy follows. -->
    <div class="card-media" class:audio={media.kind === 'audio'}>
      {#if media.kind === 'video'}
        <!-- svelte-ignore a11y_media_has_caption -->
        <video
          src={media.url}
          poster={mediaPoster}
          controls
          playsinline
          preload="metadata"
          onclick={swallow}
        ></video>
      {:else}
        <audio src={media.url} controls preload="metadata" onclick={swallow}></audio>
      {/if}
    </div>
    <!-- Stills the player did not take as its poster, so nothing an entry
         carries goes unshown just because it also carried a clip. -->
    {#if mediaImages.length > 0}
      {@render gallery(mediaImages)}
    {/if}
  {:else if documentUrl}
    <!-- An attached file. The cover is a link to the document rather than a
         lightbox trigger: zooming page 1 as a picture is a dead end. A real
         <a> keeps middle-click and copy-link working, and the card's own
         click handler already ignores anchors. -->
    <a
      class="card-image card-document"
      class:no-cover={!isImage}
      href={documentUrl}
      target="_blank"
      rel="noopener noreferrer"
      aria-label={`Open ${documentKind}: ${entry.title || 'attached document'}`}
    >
      {#if isImage}
        <img src={entry.images[0]} alt={entry.title || ''} loading="lazy" />
      {:else}
        <FileText size={32} aria-hidden="true" />
      {/if}
      <span class="doc-badge">{documentKind}</span>
    </a>
  {:else if entry.images.length > 1}
    {@render gallery(entry.images)}
  {:else if isImage}
    {@render picture(entry.images, entry.images[0], 0)}
  {/if}

  {#if hasHero && title}
    <div class="card-title">{title}</div>
  {/if}
  {#if entry.content || !hasHero}
    <div class="card-body" class:clipped use:watchClipped={(now) => (clipped = now)}>
      <div>
        {#if !hasHero && title}<h3 class="card-heading">{title}</h3>{/if}
        {#if entry.content}
          <div class="excerpt"><ReadingBody html={body} compact={openOnClick} /></div>
        {/if}
      </div>
    </div>
  {/if}
  <div class="meta">
    <a class="feed-name" href={`${base}/feeds/?feed=${entry.feed.id}`} title="Show only this feed"
      >{entry.feed.title}</a
    >
    {#if entry.sender}<span class="sender" title={entry.sender}>{entry.sender}</span>{/if}
    {#if permalink}
      <a
        href={permalink}
        class="meta-link"
        target="_blank"
        rel="noopener noreferrer"
        title="Open original"
      >
        {#if entry.published_at}
          <Timestamp value={entry.published_at} options={DATE_OPTIONS} title={false} />
        {:else}Original{/if}
      </a>
    {:else if entry.published_at}
      <Timestamp value={entry.published_at} options={DATE_OPTIONS} />
    {/if}
    <span class="meta-end">
      {#if repeatCount > 0}
        <span class="card-icon repeat-note" role="img" aria-label={repeatLabel} title={repeatLabel}>
          <Icon icon={ImageOff} size="sm" />
        </span>
      {/if}
      {#if entry.status === 'read'}
        <span class="card-icon seen-mark" role="img" aria-label="Seen" title="Seen">
          <Icon icon={Check} size="sm" />
        </span>
      {/if}
      <button
        type="button"
        class="card-icon star-btn touch-target"
        class:starred={entry.starred}
        onclick={toggleStar}
        title={entry.starred ? 'Unstar' : 'Star'}
        aria-label={entry.starred ? 'Unstar entry' : 'Star entry'}
      >
        <Icon icon={Star} size="sm" fill={entry.starred ? 'currentColor' : 'none'} />
      </button>
      {#if onOpen}
        <IconButton
          class="card-icon expand-btn"
          size="sm"
          label="Open post"
          title="Open post"
          icon={Maximize2}
          onclick={onOpen}
          touchTarget
        />
      {/if}
    </span>
  </div>
</article>
