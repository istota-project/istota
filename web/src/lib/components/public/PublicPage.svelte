<script lang="ts">
  /**
   * The frame of every signed-out page (`routes/(public)/`): the bot's mark and
   * name, a theme switch, the page's heading, its content and an optional
   * footer, in one reading column. No app nav and nothing that needs a session:
   * the root layout renders these routes bare (`$lib/publicPages`).
   *
   * `mark` is the bot icon as the server sent it (a `data:` URI) or null for
   * the octopus sigil, which the theme inverts; a photograph is never inverted.
   * `title` is the heading and, with the bot's name, the tab's title, so a
   * page that changes state changes both. `lead` is a line of body text under
   * the heading, for what the reader needs before the content.
   *
   * `sheet` is the iOS app's sign-in sheet, which the server knows and the page
   * cannot (the context's `sheet`): the sheet has chrome of its own showing the
   * host, so the page drops its footer and locks the viewport.
   *
   * `t` words the frame's own controls in the reader's language, from the
   * strings a link's answer carried (`$lib/i18n/strings`); `lang` is that
   * answer's language, set on `<html>` so a screen reader and the browser
   * read the page in it. A page with neither stays English.
   */
  import type { Snippet } from 'svelte';
  import { base } from '$app/paths';
  import { Sun, Moon } from '@lucide/svelte';
  import { IconButton, PageHeader } from '@minot/ui';
  import { theme, toggleTheme } from '$lib/stores/theme';
  import { lockViewportZoom } from '$lib/zoomPin';
  import { english, type T } from '$lib/i18n/strings';

  interface Props {
    botName: string;
    mark?: string | null;
    title: string;
    description?: string;
    lead?: string;
    children: Snippet;
    footer?: Snippet;
    sheet?: boolean;
    t?: T;
    lang?: string;
  }

  let {
    botName,
    mark = null,
    title,
    description,
    lead,
    children,
    footer,
    sheet = false,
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

<div class="public-page" class:sheet>
  <header class="public-head">
    <span class="public-bot">
      {#if mark}
        <img class="public-mark" src={mark} alt="" width="32" height="32" />
      {:else}
        <img
          class="public-mark sigil"
          src="{base}/octopus-sigil.webp"
          alt=""
          width="30"
          height="32"
        />
      {/if}
      <span class="public-name">{botName}</span>
    </span>
    <IconButton
      label={$theme === 'dark'
        ? t('page.public.light_mode', 'Switch to light mode')
        : t('page.public.dark_mode', 'Switch to dark mode')}
      icon={$theme === 'dark' ? Sun : Moon}
      tone="muted"
      onclick={toggleTheme}
    />
  </header>

  <PageHeader {title} {description} />

  {#if lead}
    <p class="public-lead">{lead}</p>
  {/if}

  <div class="public-body">
    {@render children()}
  </div>

  {#if footer && !sheet}
    <footer class="public-footer caption">{@render footer()}</footer>
  {/if}
</div>

<style>
  /* One width whatever the content: a short result and a long draft sit in
     the same column, the full width below `--public-max`. */
  .public-page {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
    box-sizing: border-box;
    width: 100%;
    max-width: var(--public-max);
    /* The column's gap spaces the header, as the settings frame's does. */
    --page-header-gap: 0;
    margin-inline: auto;
    padding: var(--space-6) var(--space-4) max(var(--space-8), var(--safe-bottom));
  }

  /* The sheet's engine may ignore the viewport lock; this still stops
     double-tap zoom there. */
  .public-page.sheet {
    touch-action: manipulation;
  }

  .public-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-3);
  }

  .public-bot {
    display: inline-flex;
    align-items: center;
    gap: var(--space-2);
  }

  /* In em, so the mark tracks the name beside it at every text scale. */
  .public-mark {
    height: 2em;
    width: auto;
    border-radius: var(--radius-sm);
  }

  .public-mark.sigil {
    filter: var(--sigil-filter);
  }

  .public-name {
    font-size: var(--text-lg);
    font-weight: var(--weight-semibold);
    color: var(--text-primary);
  }

  .public-lead {
    margin: 0;
    color: var(--text-secondary);
  }

  .public-body {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }

  @media (max-width: 640px) {
    .public-page {
      padding-inline: var(--space-3);
    }
  }
</style>
