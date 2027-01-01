/**
 * The dashboard reading the identity the root layout already resolved
 * (ISSUE-355).
 *
 * Named without the `+` for the reason `layout.svelte.test.ts` is: SvelteKit
 * reserves that prefix in `src/routes/` and `svelte-kit sync` refuses to build
 * a manifest when it finds a name it does not recognize, which takes
 * `npm run check` down with it.
 *
 * ---
 *
 * The page used to ask the server who the user was a second time and give up
 * when the answer did not come. Offline that `getMe()` rejected, the mount
 * returned early, and the whole body — every tile is a static link gated on
 * `user.features`, and the welcome card needs `bot_name` and `contact` — stayed
 * behind a null check while the shell and the "Dashboard" header rendered
 * around nothing. That is the frame with nothing in it that a cold launch in
 * airplane mode landed on once ISSUE-354 let the app boot at all.
 *
 * Mounted through the real layout rather than with a context supplied by the
 * test, because the seam is the thing that broke: the layout publishing what it
 * resolved, and the page reading it instead of asking again.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, waitFor } from '@testing-library/svelte';
import { writable } from 'svelte/store';
import type { User } from '$lib/api';
import type { NavUnreadCounts } from '$lib/api';
import { base } from '$app/paths';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

const SHELL_UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) IstotaApp/0.10.0';

function person(overrides: Partial<User['features']> = {}): User {
  return {
    username: 'alice',
    display_name: 'Alice',
    bot_name: 'Zorg',
    is_admin: false,
    contact: { email: 'alice+istota@example.test', talk: true },
    features: {
      chat: true,
      feeds: false,
      location: false,
      money: false,
      health: false,
      briefings: true,
      google_workspace: false,
      google_workspace_enabled: false,
      admin: false,
      ...overrides,
    },
  };
}

const online = writable(true);
const getMe = vi.fn<() => Promise<User>>();
const getProfile = vi.fn<() => Promise<{ profile: { timezone?: string } | null }>>();
const readUser = vi.fn<(userId: string | null) => Promise<User | null>>();
const seedUserId = vi.fn<() => string | null>();

vi.mock('$lib/stores/connectivity', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/stores/connectivity')>();
  return { ...actual, online, startConnectivity: () => () => {} };
});

vi.mock('$lib/stores/notifications', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/stores/notifications')>();
  return { ...actual, startNotificationPoll: () => {}, stopNotificationPoll: () => {} };
});

const navUnreadCounts = writable<Omit<NavUnreadCounts, 'enabled'>>({
  chat: null,
  briefings: null,
  feeds: null,
});
vi.mock('$lib/stores/navUnread', () => ({
  navUnreadCounts,
  startNavUnreadPoll: () => {},
  stopNavUnreadPoll: () => {},
}));

vi.mock('$lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/api')>();
  return { ...actual, getMe: () => getMe(), getProfile: () => getProfile() };
});

vi.mock('$lib/offline/db', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/offline/db')>();
  return {
    ...actual,
    readUser: (userId: string | null) => readUser(userId),
    writeUser: async () => {},
  };
});

vi.mock('$lib/offline/lastUser', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/offline/lastUser')>();
  return {
    ...actual,
    seedUserId: () => seedUserId(),
    rememberLastUserId: () => {},
    forgetLastUserId: () => {},
  };
});

const greetingZones: string[] = [];
vi.mock('$lib/greeting', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/greeting')>();
  return {
    ...actual,
    buildGreeting: (...args: Parameters<typeof actual.buildGreeting>) => {
      greetingZones.push(args[1]?.timeZone ?? '');
      return actual.buildGreeting(...args);
    },
  };
});

// Imported after the mocks, so the components' own imports resolve to them.
const DashboardInLayout = (await import('./dashboardInLayout.test.svelte')).default;

beforeEach(() => {
  vi.clearAllMocks();
  online.set(true);
  navUnreadCounts.set({ chat: null, briefings: null, feeds: null });
  seedUserId.mockReturnValue('alice');
  readUser.mockResolvedValue(null);
  getProfile.mockResolvedValue({ profile: { timezone: 'Europe/Warsaw' } });
  Object.defineProperty(navigator, 'userAgent', { value: SHELL_UA, configurable: true });
});

afterEach(() => {
  cleanup();
});

describe('the dashboard with no connection', () => {
  beforeEach(() => {
    online.set(false);
    getMe.mockRejectedValue(new TypeError('Failed to fetch'));
    getProfile.mockRejectedValue(new TypeError('Failed to fetch'));
    readUser.mockResolvedValue(person());
  });

  it('renders its tiles from the identity the layout resolved', async () => {
    render(DashboardInLayout);

    // The tile descriptions rather than the titles: "Chat" and "Briefings" are
    // also nav links, so the title alone would pass on a page body that painted
    // nothing at all — which is the bug.
    expect(await screen.findByText('Talk to Istota in the app')).toBeTruthy();
    expect(screen.getByText('Briefings and archive')).toBeTruthy();
  });

  it('shows only the tiles the identity carries', async () => {
    render(DashboardInLayout);
    await screen.findByText('Talk to Istota in the app');

    // `money` is false on this record, and a tile is a link into a module the
    // deployment may not have.
    expect(screen.queryByText('Accounts and reports')).toBeNull();
  });

  it('draws the welcome card even though the timezone request cannot answer', async () => {
    // `getProfile()` is a second request and already degrades to '', after
    // which `buildGreeting` falls back to the browser clock. The card is drawn
    // from the identity, so it has everything it needs offline.
    const { container } = render(DashboardInLayout);
    await screen.findByText('Talk to Istota in the app');

    await waitFor(() => expect(container.querySelector('.welcome-card')).not.toBeNull());
  });

  it('asks the server who the user is once for the whole app, not once per route', async () => {
    render(DashboardInLayout);
    await screen.findByText('Talk to Istota in the app');

    expect(getMe).toHaveBeenCalledTimes(1);
  });
});

describe('the welcome card while the timezone is outstanding', () => {
  it('holds its place in the grid and fills in without changing its note', async () => {
    // Rendered only once `/profile` answered, the card arrived after the tiles
    // and pushed every one of them down a row.
    getMe.mockResolvedValue(person());
    let answer!: (value: { profile: { timezone?: string } | null }) => void;
    getProfile.mockReturnValue(new Promise((resolve) => (answer = resolve)));

    const { container } = render(DashboardInLayout);
    await screen.findByText('Talk to Istota in the app');

    const card = container.querySelector('.welcome-card');
    expect(card).not.toBeNull();
    expect(card!.classList.contains('pending')).toBe(true);
    expect(card!.previousElementSibling).toBeNull();
    const note = container.querySelector('.welcome-note')!.textContent;

    answer({ profile: { timezone: 'Europe/Warsaw' } });

    await waitFor(() => expect(card!.classList.contains('pending')).toBe(false));
    expect(container.querySelector('.welcome-card')).toBe(card);
    expect(container.querySelector('.welcome-note')!.textContent).toBe(note);
  });
});

describe('the greeting for a user who never chose a timezone', () => {
  it('reads the clock the bot runs on, UTC, rather than the browser', async () => {
    // #978: the profile stores '' for a zone never chosen, and '' is also
    // what a failed request yields, which falls back to the browser clock.
    getMe.mockResolvedValue(person());
    getProfile.mockResolvedValue({ profile: { timezone: '' } });
    greetingZones.length = 0;

    const { container } = render(DashboardInLayout);
    await screen.findByText('Talk to Istota in the app');
    const card = container.querySelector('.welcome-card')!;
    await waitFor(() => expect(card.classList.contains('pending')).toBe(false));

    expect(greetingZones.at(-1)).toBe('UTC');
  });
});

describe('the dashboard when the connection returns', () => {
  it('follows the live identity rather than pinning the cached copy', async () => {
    // The layout swaps a cached identity for the live one on reconnect
    // (ISSUE-354). A page that read the value once at mount would keep showing
    // whatever the cache remembered — the same defect, one layer quieter.
    online.set(false);
    getMe.mockRejectedValue(new TypeError('Failed to fetch'));
    readUser.mockResolvedValue(person({ money: false }));

    render(DashboardInLayout);
    await screen.findByText('Talk to Istota in the app');
    expect(screen.queryByText('Accounts and reports')).toBeNull();

    getMe.mockResolvedValue(person({ money: true }));
    online.set(true);

    expect(await screen.findByText('Accounts and reports')).toBeTruthy();
  });
});

describe('the dashboard with a connection', () => {
  it('renders without a second identity request of its own', async () => {
    getMe.mockResolvedValue(person({ feeds: true }));

    render(DashboardInLayout);

    expect(await screen.findByText('All your feeds in one place')).toBeTruthy();
    expect(getMe).toHaveBeenCalledTimes(1);
  });
});

describe('the files dashboard card', () => {
  it('links to Files when enabled', async () => {
    getMe.mockResolvedValue(person({ workspace: true }));
    render(DashboardInLayout);

    const card = await screen.findByRole('link', {
      name: 'Files Your files, shares and relics',
    });
    expect(card.getAttribute('href')).toBe(`${base}/files`);
  });

  it.each([false, undefined])('hides the card when workspace is %s', async (workspace) => {
    getMe.mockResolvedValue(person({ workspace }));
    render(DashboardInLayout);
    await screen.findByText('Talk to Istota in the app');

    expect(screen.queryByText('Your files, shares and relics')).toBeNull();
  });

  it('shows the card from a cached offline identity', async () => {
    online.set(false);
    getMe.mockRejectedValue(new TypeError('Failed to fetch'));
    getProfile.mockRejectedValue(new TypeError('Failed to fetch'));
    readUser.mockResolvedValue(person({ workspace: true }));
    render(DashboardInLayout);

    expect(
      await screen.findByRole('link', { name: 'Files Your files, shares and relics' }),
    ).toBeTruthy();
  });
});

describe('the groups dashboard card', () => {
  it('links to Groups after Files when enabled', async () => {
    getMe.mockResolvedValue(person({ workspace: true, groups: true }));
    render(DashboardInLayout);

    const card = await screen.findByRole('link', {
      name: 'Groups Notebooks, members, rooms',
    });
    expect(card.getAttribute('href')).toBe(`${base}/groups/`);
    const files = screen.getByRole('link', { name: 'Files Your files, shares and relics' });
    expect(files.compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it.each([false, undefined])('hides the card when groups is %s', async (groups) => {
    getMe.mockResolvedValue(person({ groups }));
    render(DashboardInLayout);
    await screen.findByText('Talk to Istota in the app');

    expect(screen.queryByText('Notebooks, members, rooms')).toBeNull();
  });
});

describe('unread counts on the cards', () => {
  const chatCard = async () =>
    (await screen.findByText('Talk to Istota in the app')).closest('.feature-card')!;

  it('shows each count by its title and names the card with the exact one', async () => {
    getMe.mockResolvedValue({ ...person({ feeds: true }), show_nav_unread_badges: true });
    navUnreadCounts.set({ chat: 1, briefings: 0, feeds: 128 });
    render(DashboardInLayout);

    expect((await chatCard()).querySelector('.feature-title .count-pill')).toHaveTextContent('1');
    expect(
      screen.getByRole('link', { name: 'Chat 1 unread message Talk to Istota in the app' }),
    ).toBeTruthy();
    const feeds = screen.getByRole('link', {
      name: 'Feeds 128 unread entries All your feeds in one place',
    });
    expect(feeds.closest('.feature-card')!.querySelector('.count-pill')).toHaveTextContent('99+');
    expect(screen.getByRole('link', { name: 'Briefings Briefings and archive' })).toBeTruthy();

    navUnreadCounts.set({ chat: null, briefings: null, feeds: null });
    await waitFor(async () => expect((await chatCard()).querySelector('.count-pill')).toBeNull());
  });

  it('shows none while the setting is off', async () => {
    getMe.mockResolvedValue(person());
    navUnreadCounts.set({ chat: 4, briefings: 2, feeds: 128 });
    render(DashboardInLayout);

    expect((await chatCard()).querySelector('.count-pill')).toBeNull();
  });
});

/* jsdom does no layout, so the phone grid is held by the rule itself: the
   shared auto-fit wall would put one tile per row below about 430px. */
describe('dashboard grid on a phone', () => {
  const source = readFileSync(join(process.cwd(), 'src/routes/+page.svelte'), 'utf8');

  it('holds the tiles at two per row at phone width', () => {
    const block = source.match(/@media \(max-width: 640px\) \{([\s\S]*?)\n {2}\}/)?.[1] ?? '';
    expect(block).toMatch(
      /\.feature-grid \{[^}]*grid-template-columns: repeat\(2, minmax\(0, 1fr\)\)/,
    );
  });

  /* The welcome row stays content-height while it holds the row alone, and
     joins the tiles' equal height only once a fourth track puts tiles beside it. */
  it('gives every row one height only once tiles share the welcome row', () => {
    expect(source).toMatch(/\.feature-grid \{\s*grid-template-rows: auto;\s*grid-auto-rows: 1fr;/);
    const block =
      source.match(
        /@container dashboard \(min-width: calc\(4 \* 200px \+ 3rem\)\) \{([\s\S]*?)\n {2}\}/,
      )?.[1] ?? '';
    expect(block).toMatch(/\.feature-grid \{\s*grid-template-rows: none;/);
    expect(source).toMatch(/\.dashboard \{\s*container: dashboard \/ inline-size;/);
    expect(source).toContain('--card-min: 200px; --card-gap: var(--card-pane-pad);');
  });
});
