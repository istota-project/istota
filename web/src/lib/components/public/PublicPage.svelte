<script lang="ts">
  /**
   * The frame of every signed-out page (`routes/(public)/`). No app nav and
   * nothing that needs a session: the root layout renders these routes bare
   * (`$lib/publicPages`).
   *
   * Every one is the same card: the bot's mark, its name and the page's heading
   * centred in a narrow card on a warm glow, the footer under the card. `wide`
   * widens the card to a reading measure for a page that shows somebody's text
   * at length (the held-draft review), and changes nothing else.
   *
   * `mark` is the bot icon as the server sent it (a `data:` URI) or null for
   * the octopus sigil, which the theme inverts; a photograph is never inverted.
   * `title` is the heading and, with the bot's name, the tab's title, so a
   * page that changes state changes both. `lead` is a line of body text under
   * the heading, for what the reader needs before the content. `tagline`
   * takes the heading's place under the bot's name, for a page whose own line
   * says more than its heading (the held draft's reason); the heading stays the
   * tab's title and the page's `h1` for a screen reader.
   *
   * `sheet` is the iOS app's sign-in sheet, which the server knows and the page
   * cannot (the context's `sheet`): the sheet has chrome of its own showing the
   * host, so the page drops the footer and locks the viewport. It keeps the
   * card, so the app's pages look like every other signed-out page.
   *
   * `t` words the frame's own controls in the reader's language, from the
   * strings a link's answer carried (`$lib/i18n/strings`); `lang` is that
   * answer's language, set on `<html>` so a screen reader and the browser
   * read the page in it. A page with neither stays English.
   */
  import type { Snippet } from 'svelte';
  import { base } from '$app/paths';
  import { Sun, Moon } from '@lucide/svelte';
  import { IconButton } from '@minot/ui';
  import { theme, toggleTheme } from '$lib/stores/theme';
  import { lockViewportZoom } from '$lib/zoomPin';
  import { english, type T } from '$lib/i18n/strings';

  interface Props {
    botName: string;
    mark?: string | null;
    title: string;
    description?: string;
    lead?: string;
    tagline?: string;
    children: Snippet;
    footer?: Snippet;
    sheet?: boolean;
    wide?: boolean;
    t?: T;
    lang?: string;
  }

  let {
    botName,
    mark = null,
    title,
    description,
    lead,
    tagline,
    children,
    footer,
    sheet = false,
    wide = false,
    t = english,
    lang,
  }: Props = $props();

  $effect(() => {
    if (lang) document.documentElement.lang = lang;
  });

  $effect(() => {
    if (sheet) return lockViewportZoom();
  });
</script>

<svelte:head>
  <title>{title} · {botName}</title>
</svelte:head>

{#snippet themeSwitch()}
  <IconButton
    label={$theme === 'dark'
      ? t('page.public.light_mode', 'Switch to light mode')
      : t('page.public.dark_mode', 'Switch to dark mode')}
    icon={$theme === 'dark' ? Sun : Moon}
    tone="muted"
    onclick={toggleTheme}
  />
{/snippet}

{#snippet markImage(size: number)}
  {#if mark}
    <img class="public-mark" src={mark} alt="" width={size} height={size} />
  {:else}
    <img
      class="public-mark sigil"
      src="{base}/octopus-sigil.webp"
      alt=""
      width={Math.round((size * 30) / 32)}
      height={size}
    />
  {/if}
{/snippet}

<div class="public-stage" class:sheet>
  <main class="public-card" class:wide>
    <div class="public-theme">{@render themeSwitch()}</div>
    <header class="public-card-head">
      {@render markImage(72)}
      <p class="public-card-name">{botName}</p>
      <h1 class="public-card-title" class:visually-hidden={!!tagline}>{title}</h1>
      {#if tagline}
        <p class="public-card-title">{tagline}</p>
      {/if}
      {#if description}
        <p class="public-card-lead caption">{description}</p>
      {/if}
      {#if lead}
        <p class="public-card-lead">{lead}</p>
      {/if}
    </header>

    <div class="public-body">
      {@render children()}
    </div>
  </main>

  {#if footer && !sheet}
    <footer class="public-card-footer caption">{@render footer()}</footer>
  {/if}
</div>

<style>
  .public-mark {
    border-radius: var(--radius-sm);
  }

  .public-mark.sigil {
    filter: var(--sigil-filter);
  }

  .public-body {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }

  /* The stage fills the viewport and centres the card, with the glow drawn
     from above the top edge. Centred by auto margins rather than
     justify-content, so a card taller than the window starts at the top and
     scrolls instead of being cut off above it. */
  .public-stage {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: var(--space-4);
    box-sizing: border-box;
    /* The body is a column flex box as tall as the window; a stage allowed to
       shrink stops at that height and a taller card runs over its padding. */
    flex-shrink: 0;
    min-height: 100dvh;
    padding: max(var(--space-6), var(--safe-top)) max(var(--space-4), var(--safe-right))
      max(var(--space-6), var(--safe-bottom)) max(var(--space-4), var(--safe-left));
    background-color: var(--surface-base);
    background-image: radial-gradient(
      60rem 32rem at 50% -8rem,
      var(--public-glow),
      transparent 70%
    );
  }

  /* In the card's own corner rather than the window's: on a phone the card
     is nearly the window's width and its corner is where the window's is. */
  .public-theme {
    position: absolute;
    top: var(--space-2);
    right: var(--space-2);
  }

  .public-stage > * {
    flex-shrink: 0;
  }
  .public-card {
    margin-top: auto;
  }
  /* The empty spacer would add the stage's gap below the last child, so the
     bottom edge would sit a gap further from the card than the top. */
  .public-stage::after {
    content: '';
    margin-top: auto;
    margin-bottom: calc(-1 * var(--space-4));
  }

  .public-card {
    position: relative;
    box-sizing: border-box;
    width: 100%;
    max-width: var(--public-card-max);
    padding: var(--space-6);
    background: var(--surface-card);
    border: 1px solid var(--border-subtle);
    border-radius: var(--public-card-radius);
    box-shadow: var(--shadow-overlay), var(--shadow-lg);
    /* The card's controls: one taller, rounder tier for every field, tab and
       button in it, set the way `.control-row` sets the field tier. */
    --control-height-lg: var(--public-control-height);
    --control-height-sm: var(--control-height-lg);
    --control-height-md: var(--control-height-lg);
    --control-radius: var(--public-control-radius);
    --radius-sm: var(--public-field-radius);
  }

  /* A reading measure for an email, the old column's width. */
  .public-card.wide {
    max-width: var(--public-max);
  }

  .public-card-head {
    display: flex;
    flex-direction: column;
    align-items: center;
    margin-bottom: var(--space-4);
    text-align: center;
  }

  /* The sigil is a flat silhouette and needs no badge chrome; the bot icon is
     a photograph and gets the card's softer corner. */
  .public-card-head .public-mark {
    height: 2.5rem;
    width: auto;
    margin-bottom: var(--space-2);
  }

  .public-card-head .public-mark:not(.sigil) {
    border-radius: var(--public-card-radius);
  }

  .public-card-name {
    margin: 0;
    font-size: var(--text-lg);
    font-weight: var(--weight-semibold);
    letter-spacing: -0.01em;
    color: var(--text-primary);
  }

  /* The page's heading reads as the card's tagline under the bot's name. */
  .public-card-title {
    margin: 0;
    font-size: var(--text-sm);
    font-weight: var(--weight-regular);
    color: var(--text-muted);
  }

  .public-card-lead {
    margin: var(--space-2) 0 0;
    color: var(--text-secondary);
  }

  .public-card-footer :global(a) {
    color: var(--text-secondary);
    text-decoration: none;
    border-bottom: 1px solid var(--border-default);
  }

  .public-card-footer :global(a:hover) {
    color: var(--accent-amber);
    border-bottom-color: var(--accent-amber);
  }

  /* The sheet's engine may ignore the viewport lock; this still stops
     double-tap zoom there. */
  .public-stage.sheet {
    touch-action: manipulation;
  }

  @media (prefers-reduced-motion: reduce) {
    .public-card-footer :global(a) {
      transition: none;
    }
  }
</style>
