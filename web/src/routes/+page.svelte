<script lang="ts">
  import { base } from '$app/paths';
  import { getProfile } from '$lib/api';
  import { onMount } from 'svelte';
  import {
    FolderOpen,
    HeartPulse,
    MapPin,
    MessageSquare,
    Newspaper,
    Rss,
    Users,
    Wallet,
  } from '@lucide/svelte';
  import { buildGreeting, noteSegments, type Greeting } from '$lib/greeting';
  import { AppShell, Card, CountPill, ShellHeader } from '@minot/ui';
  import { navUnreadCounts } from '$lib/stores/navUnread';
  import { unreadPhrase, type UnreadSection } from '$lib/unreadLabel';
  import { getCurrentUser } from '$lib/userContext';

  /* The identity the root layout resolved, not a second `/me` of this page's
     own (ISSUE-355). Nothing here is network data: every tile is a static link
     gated on `user.features` and the welcome card needs `bot_name` and
     `contact`, so with the fetch here the page had nothing to draw whenever it
     failed — which offline is always, and which is why a cold launch in
     airplane mode landed on a header with an empty frame under it. */
  const identity = getCurrentUser();
  const user = $derived(identity.user);

  /* The navigation's counts, polled by the root layout and under its setting. */
  const unread = $derived(user.show_nav_unread_badges ? $navUnreadCounts : null);

  /* `null` until the timezone question has been answered, including answered
     with '' — which is what an unreachable `/profile` yields. The card is in
     the grid from the first paint so the tiles never move when it fills in;
     only its text waits, so the greeting is not drawn once from the browser
     clock and again a request later. */
  let timeZone = $state<string | null>(null);
  onMount(async () => {
    timeZone = await userTimezone();
  });

  /* Rolled once per mount, so the rebuild when the timezone lands changes the
     daypart and nothing else: the hidden placeholder text is the text that
     appears, and the card keeps its height. */
  const rolls = [Math.random(), Math.random()];

  /* Derived rather than built once at mount: the layout swaps a cached identity
     for the live one when the connection returns (ISSUE-354), and a greeting
     pinned at mount would go on speaking as whoever the cache remembered. */
  const welcome: Greeting = $derived.by(() => {
    let next = 0;
    return buildGreeting(user.bot_name, {
      timeZone: timeZone ?? '',
      random: () => rolls[next++ % rolls.length],
      // Tips are only shown when they're true of this deployment, so they are
      // gated on the same payload the tiles below are.
      tips: {
        email: user.contact?.email,
        talk: user.contact?.talk,
        features: user.features,
      },
    });
  });

  /* The profile timezone is what the bot itself runs on, so the greeting should
     agree with it rather than with wherever this browser happens to be: a zone
     never chosen is stored as '' and the bot runs on UTC then. It is a second
     request, so a failure just yields '' and `buildGreeting` falls back to the
     browser clock. */
  async function userTimezone(): Promise<string> {
    try {
      const { profile } = await getProfile();
      return profile ? profile.timezone || 'UTC' : '';
    } catch {
      return '';
    }
  }
</script>

<!-- The card's link is named by the card's content, so the exact count is there
     in words and the capped digits are left out of it. -->
{#snippet unreadPill(section: UnreadSection, count: number | null | undefined)}
  {#if count}
    <span class="feature-count" aria-hidden="true"><CountPill {count} /></span>
    <span class="visually-hidden">{unreadPhrase(section, count)}</span>
  {/if}
{/snippet}

<AppShell>
  {#snippet header()}
    <ShellHeader title="Dashboard" />
  {/snippet}

  <div class="dashboard card-pane">
    <!-- One grid, so the tiles flow around the welcome card: it takes the first
       three tracks and whatever fits beside it fills out the row. -->
    <div
      class="feature-grid card-grid"
      style="--card-min: 200px; --card-gap: var(--card-pane-pad);"
    >
      <Card class={timeZone === null ? 'welcome-card pending' : 'welcome-card'}>
        <img class="welcome-sigil" src="{base}/octopus-sigil.webp" alt="" width="19" height="20" />
        <div class="welcome-text">
          <p class="welcome-greeting">{welcome.greeting}</p>
          <!-- Rendered segment by segment rather than as one string, so the
             address is a real mailto link. Kept on one line (and off
             prettier) because a break between the tags would put a space
             either side of the link, inside a sentence. -->
          <!-- prettier-ignore -->
          <p class="welcome-note">{#each noteSegments(welcome.note, user.contact?.email) as segment}{#if segment.mailto}<a href="mailto:{segment.mailto}">{segment.text}</a>{:else}{segment.text}{/if}{/each}</p>
        </div>
      </Card>
      {#if user.features.chat}
        <Card href="{base}/chat" class="feature-card">
          <div class="feature-title title-section">
            <MessageSquare aria-hidden="true" /><span class="truncate">Chat</span>
            {@render unreadPill('Chat', unread?.chat)}
          </div>
          <div class="feature-desc description">Talk to Istota in the app</div>
        </Card>
      {/if}
      {#if user.features.files ?? user.features.workspace}
        <Card href="{base}/files" class="feature-card">
          <div class="feature-title title-section"><FolderOpen aria-hidden="true" />Files</div>
          <div class="feature-desc description">Your files, shares and relics</div>
        </Card>
      {/if}
      {#if user.features.groups}
        <Card href="{base}/groups/" class="feature-card">
          <div class="feature-title title-section"><Users aria-hidden="true" />Groups</div>
          <div class="feature-desc description">Notebooks, members, rooms</div>
        </Card>
      {/if}
      {#if user.features.briefings}
        <Card href="{base}/briefings" class="feature-card">
          <div class="feature-title title-section">
            <Newspaper aria-hidden="true" /><span class="truncate">Briefings</span>
            {@render unreadPill('Briefings', unread?.briefings)}
          </div>
          <div class="feature-desc description">Briefings and archive</div>
        </Card>
      {/if}
      {#if user.features.feeds}
        <Card href="{base}/feeds" class="feature-card">
          <div class="feature-title title-section">
            <Rss aria-hidden="true" /><span class="truncate">Feeds</span>
            {@render unreadPill('Feeds', unread?.feeds)}
          </div>
          <div class="feature-desc description">All your feeds in one place</div>
        </Card>
      {/if}
      {#if user.features.location}
        <Card href="{base}/location" class="feature-card">
          <div class="feature-title title-section"><MapPin aria-hidden="true" />Location</div>
          <div class="feature-desc description">GPS tracking and map</div>
        </Card>
      {/if}
      {#if user.features.money}
        <Card href="{base}/money" class="feature-card">
          <div class="feature-title title-section"><Wallet aria-hidden="true" />Money</div>
          <div class="feature-desc description">Accounts and reports</div>
        </Card>
      {/if}
      {#if user.features.health}
        <Card href="{base}/health" class="feature-card">
          <div class="feature-title title-section"><HeartPulse aria-hidden="true" />Health</div>
          <div class="feature-desc description">Body stats and lab results</div>
        </Card>
      {/if}
    </div>
  </div>
</AppShell>

<style>
  /* The welcome card is a row, the sigil beside the two lines, with the bot's
     amber on its leading edge. */
  .feature-grid :global(.welcome-card) {
    grid-column: 1 / -1;
    flex-direction: row;
    align-items: flex-start;
    border-left: 2px solid var(--accent-amber);
  }
  /* Three tracks exist from ~740px up (200px min + 1rem gap against the 1rem
	   pane padding, with room for a scrollbar), so the span can't spill into an
	   implicit fourth column. Below it the card is the full row, like every
	   other card on a phone. Set at 769px, the mobile breakpoint's complement,
	   rather than the 760px it was derived at — a one-off value that close to
	   the shared one leaves a 9px band where this page alone changes layout. */
  @media (min-width: 769px) {
    .feature-grid :global(.welcome-card) {
      grid-column: span 3;
    }
  }
  /* Tall enough to span both lines of copy (roughly their two line boxes plus
	   the gap between them). Sized in em, so it keeps that relationship as the
	   text-scale preference moves. --sigil-filter carries the light-theme
	   inversion (see app.css). */
  .welcome-sigil {
    /* The greeting's size, so the margin is the space above its capitals and the two tops meet. */
    font-size: 0.95rem;
    margin-top: calc((1lh - 1cap) / 2);
    height: 2.5em;
    width: auto;
    flex: none;
    filter: var(--sigil-filter);
  }
  .welcome-text {
    min-width: 0;
  }
  .feature-grid :global(.welcome-card.pending .welcome-text) {
    visibility: hidden;
  }
  .welcome-greeting {
    margin: 0;
    font-weight: var(--weight-semibold);
    font-size: 0.95rem;
    color: var(--text-primary);
  }
  .welcome-note {
    margin: var(--space-1) 0 0;
    font-size: var(--text-base);
    color: var(--text-muted);
    /* A plus-address is one unbroken token and can be long; on a phone it would
		   otherwise run past the card's edge rather than wrap. */
    overflow-wrap: anywhere;
  }
  .welcome-note a {
    color: var(--accent-blue);
    text-decoration: none;
  }
  .welcome-note a:hover {
    text-decoration: underline;
  }

  /* Equal-height cards at every width. Without `grid-auto-rows: 1fr` each grid
	   row sizes to its own content, so a description that wraps to two lines
	   (Health, Money) makes that row taller than the rest — most visible in the
	   single-column phone layout, where every card is its own row.

	   The welcome card is the first item, so `grid-template-rows: auto` exempts
	   the row it leads from that equalisation while rows 2+ stay 1fr. That is
	   what lets it be content-height wherever it holds the row alone (every
	   width up to three columns, the phone layout included) instead of being
	   stretched to a tile's height. From four columns up it shares the row with
	   tiles, so the container rule below drops the exemption and every row,
	   the welcome card's included, takes one height. */
  .feature-grid {
    grid-template-rows: auto;
    grid-auto-rows: 1fr;
  }
  /* Four auto-fit tracks fit from 4 × --card-min + 3 gaps (200px, and the 1rem
     --card-pane-pad). A query can't read either custom property, so keep these
     numbers in step with the grid's inline style. */
  .dashboard {
    container: dashboard / inline-size;
  }
  @container dashboard (min-width: calc(4 * 200px + 3rem)) {
    .feature-grid {
      grid-template-rows: none;
    }
  }
  /* One step roomier than Card's md padding at each of its breakpoints. */
  .feature-grid > :global(.ui-card) {
    padding: var(--space-6);
  }
  @media (max-width: 768px) {
    .feature-grid > :global(.ui-card) {
      padding: var(--space-4);
    }
  }
  /* A tile's title and description sit one step apart, not the card's gap. */
  .feature-grid :global(.feature-card) {
    gap: var(--space-1);
  }
  /* Two tiles a row on a phone. The auto-fit wall drops to one column below
     about 430px, where a single tile per row scrolls the module list off the
     screen. Above 640px auto-fit already gives two or more. After the base
     rules, which it overrides at equal specificity. */
  @media (max-width: 640px) {
    .feature-grid {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    .feature-grid > :global(.ui-card) {
      padding: var(--space-3);
    }
  }
  .feature-title {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    color: var(--text-primary);
  }
  .feature-count {
    display: flex;
    flex: none;
    margin-left: auto;
  }
  /* Smaller on a phone, where the longest title and `99+` share half the row. */
  @media (max-width: 640px) {
    .feature-count :global(.count-pill) {
      min-width: 0.95rem;
      height: 0.95rem;
    }
    .feature-count :global(.count-pill:not(.single)) {
      padding: 0 var(--space-1);
    }
  }
  /* Size the glyph in CSS rather than through lucide's `size` prop, which
	   bakes a px number into the width/height attributes and so wouldn't
	   follow the text-scale preference. */
  .feature-title :global(svg) {
    flex: none;
    width: 1.15em;
    height: 1.15em;
    color: var(--accent-amber);
  }
  /* A title and its count stay on one line down to 320px, at every text size:
     "Briefings" with `99+` is the longest. First the gaps close, then the icon
     goes. In rem, since larger text runs out of room on a wider phone. */
  @container dashboard (max-width: 20rem) {
    .feature-grid {
      gap: var(--space-2);
    }
    .feature-title {
      gap: var(--space-1);
    }
  }
  @container dashboard (max-width: 17rem) {
    .feature-grid > :global(.ui-card) {
      padding-inline: var(--space-2);
    }
    .feature-title :global(svg) {
      display: none;
    }
  }
</style>
