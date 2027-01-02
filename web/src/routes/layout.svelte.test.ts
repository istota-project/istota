/**
 * The root layout's identity gate (ISSUE-354).
 *
 * Named without the `+`, unlike every other file beside it: SvelteKit reserves
 * that prefix, and `svelte-kit sync` refuses to build a manifest at all when it
 * finds one it does not recognize — which takes `npm run check` down with it.
 *
 * ---
 *
 * Everything the offline work built sits under `{@render children()}`, and the
 * layout renders that branch only once `getMe()` has answered. A cold launch
 * with no connection is exactly the case where it cannot, so the whole feature
 * turned on one `catch` here: the cached room list, the cached transcripts, the
 * banner and the send queue were all present, correct and unreachable behind
 * "Failed to load user info".
 *
 * What is asserted is the three-way split that catch now makes. Unreachable
 * with a cached identity paints the app; `AuthError` still ends the session,
 * without exception; anything else — a reachable server saying no, or no cached
 * identity to fall back on — still shows the error, which is the honest answer
 * on a first launch.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, waitFor, fireEvent } from '@testing-library/svelte';
import { writable } from 'svelte/store';
import { createRawSnippet } from 'svelte';
// The stub itself, as the other route tests import it: `$app/state`'s own type
// will not take an arbitrary URL.
import { page } from '../../vitest-stubs/app-state.svelte';
import type { NavUnreadCounts, User } from '$lib/api';

const SHELL_UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) IstotaApp/0.10.0';
const BROWSER_UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/605.1.15';

function person(username = 'alice', displayName = 'Alice'): User {
  return {
    username,
    display_name: displayName,
    bot_name: 'Istota',
    is_admin: false,
    features: {
      chat: true,
      feeds: false,
      location: false,
      money: false,
      health: false,
      briefings: false,
      google_workspace: false,
      google_workspace_enabled: false,
      admin: false,
    },
  };
}

// The connectivity store is the layout's answer to "was that a gap or a
// server?", so it is the one thing these tests drive directly. A plain
// writable, since `apiFetch` — what normally reports into it — never runs
// behind a mocked `getMe`.
const online = writable(true);
const startNavUnreadPoll = vi.fn();
const stopNavUnreadPoll = vi.fn();
const navUnreadCounts = writable<Omit<NavUnreadCounts, 'enabled'>>({
  chat: null,
  briefings: null,
  feeds: null,
});
vi.mock('$lib/stores/navUnread', () => ({
  startNavUnreadPoll,
  stopNavUnreadPoll,
  navUnreadCounts,
}));
const startNotificationPoll = vi.fn();
const stopNotificationPoll = vi.fn();
const getMe = vi.fn<() => Promise<User>>();
const readUser = vi.fn<(userId: string | null) => Promise<User | null>>();
const writeUser = vi.fn<(userId: string | null, user: User) => Promise<void>>();
const rememberLastUserId = vi.fn();
const forgetLastUserId = vi.fn();
const seedUserId = vi.fn<() => string | null>();
const startConnectivity = vi.fn(() => () => {});

vi.mock('$lib/stores/connectivity', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/stores/connectivity')>();
  return { ...actual, online, startConnectivity: () => startConnectivity() };
});

vi.mock('$lib/stores/notifications', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/stores/notifications')>();
  return { ...actual, startNotificationPoll, stopNotificationPoll };
});

vi.mock('$lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/api')>();
  return { ...actual, getMe: () => getMe() };
});

vi.mock('$lib/offline/db', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/offline/db')>();
  return {
    ...actual,
    readUser: (userId: string | null) => readUser(userId),
    writeUser: (userId: string | null, user: User) => writeUser(userId, user),
  };
});

vi.mock('$lib/offline/lastUser', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/offline/lastUser')>();
  return {
    ...actual,
    seedUserId: () => seedUserId(),
    rememberLastUserId: (id: string | null) => rememberLastUserId(id),
    forgetLastUserId: () => forgetLastUserId(),
  };
});

// Imported after the mocks, so the component's own imports resolve to them.
const Layout = (await import('./+layout.svelte')).default;

/** An empty snippet, so what is asserted is the branch and not what fills it. */
const children = (() => {}) as unknown as import('svelte').Snippet;

function useAgent(ua: string) {
  Object.defineProperty(navigator, 'userAgent', { value: ua, configurable: true });
}

beforeEach(() => {
  localStorage.clear();
  vi.clearAllMocks();
  navUnreadCounts.set({ chat: null, briefings: null, feeds: null });
  online.set(true);
  seedUserId.mockReturnValue('alice');
  readUser.mockResolvedValue(null);
  writeUser.mockResolvedValue(undefined);
  useAgent(SHELL_UA);
});

afterEach(() => {
  cleanup();
  page.url = new URL('http://localhost/');
});

describe('the root layout with no connection', () => {
  it('renders the app from the cached identity when the server is unreachable', async () => {
    online.set(false);
    getMe.mockRejectedValue(new TypeError('Failed to fetch'));
    readUser.mockResolvedValue(person());

    render(Layout, { children });

    // The nav is what the `{:else if user}` branch paints, so finding the
    // display name is the branch having been taken — the error branch renders
    // none of it.
    expect(await screen.findByText('Alice')).toBeTruthy();
    expect(screen.queryByText('Failed to load user info')).toBeNull();
    expect(readUser).toHaveBeenCalledWith('alice');
  });

  it('does not start the notification poll it cannot reach', async () => {
    online.set(false);
    getMe.mockRejectedValue(new TypeError('Failed to fetch'));
    readUser.mockResolvedValue(person());

    render(Layout, { children });
    await screen.findByText('Alice');

    expect(startNotificationPoll).not.toHaveBeenCalled();
  });

  it('does not write back the identity it just read from the cache', async () => {
    online.set(false);
    getMe.mockRejectedValue(new TypeError('Failed to fetch'));
    readUser.mockResolvedValue(person());

    render(Layout, { children });
    await screen.findByText('Alice');

    // Re-storing it would push its own expiry out forever, and re-pointing the
    // pointer at what the pointer answered with would make it self-confirming.
    expect(writeUser).not.toHaveBeenCalled();
    expect(rememberLastUserId).not.toHaveBeenCalled();
  });

  it('still shows the error when there is no cached identity to fall back on', async () => {
    online.set(false);
    getMe.mockRejectedValue(new TypeError('Failed to fetch'));
    readUser.mockResolvedValue(null);

    render(Layout, { children });

    expect(await screen.findByText('Failed to load user info')).toBeTruthy();
  });

  it('reads nothing when no pointer says whose cache to read', async () => {
    online.set(false);
    seedUserId.mockReturnValue(null);
    getMe.mockRejectedValue(new TypeError('Failed to fetch'));

    render(Layout, { children });

    expect(await screen.findByText('Failed to load user info')).toBeTruthy();
    expect(readUser).not.toHaveBeenCalled();
  });

  it('adopts the live user and starts the poll once the connection returns', async () => {
    online.set(false);
    getMe.mockRejectedValue(new TypeError('Failed to fetch'));
    readUser.mockResolvedValue(person('alice', 'Alice'));

    render(Layout, { children });
    await screen.findByText('Alice');

    getMe.mockResolvedValue(person('alice', 'Alice Renamed'));
    online.set(true);

    expect(await screen.findByText('Alice Renamed')).toBeTruthy();
    await waitFor(() => expect(startNotificationPoll).toHaveBeenCalled());
  });

  it('retries from the error page too, not only from a cached boot', async () => {
    // The error page is the one screen with no way out of its own — there is no
    // reload affordance in the shell — so it is the one that most needs this.
    online.set(false);
    seedUserId.mockReturnValue(null);
    getMe.mockRejectedValue(new TypeError('Failed to fetch'));

    render(Layout, { children });
    await screen.findByText('Failed to load user info');

    getMe.mockResolvedValue(person());
    online.set(true);

    expect(await screen.findByText('Alice')).toBeTruthy();
    expect(screen.queryByText('Failed to load user info')).toBeNull();
  });

  it('does not let a slow failing load paint over the live one that overtook it', async () => {
    // `getMe` is bounded but not instant, so two loads can be in flight: a
    // reconnect starts a second while the first is still stalling. Without a
    // generation guard the slow one wins whatever it has, which here is a
    // month-old cached record painted over the identity just resolved.
    online.set(false);
    let failStalled: (e: Error) => void = () => {};
    getMe.mockReturnValueOnce(
      new Promise<User>((_resolve, reject) => {
        failStalled = reject;
      }),
    );
    readUser.mockResolvedValue(person('alice', 'Alice Cached'));

    render(Layout, { children });

    getMe.mockResolvedValue(person('alice', 'Alice Live'));
    online.set(true);
    expect(await screen.findByText('Alice Live')).toBeTruthy();

    // Only now does the stalled first load give up, against a store that has
    // gone offline again in the meantime — so its fallback would find the cache.
    online.set(false);
    failStalled(new TypeError('Failed to fetch'));
    await waitFor(() => expect(screen.getByText('Alice Live')).toBeTruthy());
    expect(screen.queryByText('Alice Cached')).toBeNull();
  });

  it('picks the live identity back up when the user returns to the app', async () => {
    // A retry that fails against a server that *answered* leaves the store
    // online, so no further connectivity edge is coming. Without the
    // visibility listener the app would hold the stale identity for the life of
    // the page, silently.
    online.set(false);
    getMe.mockRejectedValue(new TypeError('Failed to fetch'));
    readUser.mockResolvedValue(person('alice', 'Alice Cached'));

    render(Layout, { children });
    await screen.findByText('Alice Cached');

    getMe.mockRejectedValue(new Error('API error: 500'));
    online.set(true);
    await waitFor(() => expect(getMe).toHaveBeenCalledTimes(2));
    expect(screen.getByText('Alice Cached')).toBeTruthy();

    getMe.mockResolvedValue(person('alice', 'Alice Live'));
    document.dispatchEvent(new Event('visibilitychange'));

    expect(await screen.findByText('Alice Live')).toBeTruthy();
  });
});

describe('the root layout with a server that answered', () => {
  it('caches the user it was given, under the id the cache is namespaced by', async () => {
    getMe.mockResolvedValue(person());

    render(Layout, { children });
    await screen.findByText('Alice');

    expect(writeUser).toHaveBeenCalledWith('alice', expect.objectContaining({ username: 'alice' }));
    expect(rememberLastUserId).toHaveBeenCalledWith('alice');
    expect(startNotificationPoll).toHaveBeenCalled();
  });

  it('stores nothing in a browser, where nothing could read it back', async () => {
    // The pointer is written everywhere — one string, nothing personal. The
    // record is not: it carries the user's inbound address, no browser can read
    // it back (`seedUserId` is shell-gated), and "Clear offline data" is behind
    // the same gate, so a browser would have no way to remove it.
    useAgent(BROWSER_UA);
    getMe.mockResolvedValue(person());

    render(Layout, { children });
    await screen.findByText('Alice');

    expect(writeUser).not.toHaveBeenCalled();
    expect(rememberLastUserId).toHaveBeenCalledWith('alice');
  });

  it('shows the error for a reachable server that failed, cached identity or not', async () => {
    // A 500 is not a gap: `apiFetch` reports it as a server that answered, so
    // the store stays online and the cached identity must not stand in for it.
    getMe.mockRejectedValue(new Error('API error: 500'));
    readUser.mockResolvedValue(person());

    render(Layout, { children });

    expect(await screen.findByText('Failed to load user info')).toBeTruthy();
    expect(readUser).not.toHaveBeenCalled();
  });

  it('ends the session on an auth failure, whatever is cached and whatever the store says', async () => {
    // The one path that must not change: a dead session and a dead network are
    // different answers. Offline *and* 401 is still 401.
    online.set(false);
    readUser.mockResolvedValue(person());
    const { AuthError } = await import('$lib/api');
    getMe.mockRejectedValue(new AuthError());

    render(Layout, { children });

    await waitFor(() => expect(forgetLastUserId).toHaveBeenCalled());
    expect(readUser).not.toHaveBeenCalled();
    expect(screen.queryByText('Alice')).toBeNull();
  });

  describe('where an expired session sends the browser', () => {
    const original = Object.getOwnPropertyDescriptor(window, 'location')!;
    let target: { href: string };

    beforeEach(() => {
      target = { href: '' };
      Object.defineProperty(window, 'location', { value: target, configurable: true });
    });
    afterEach(() => Object.defineProperty(window, 'location', original));

    it.each([
      ['/notes/new/', '/login?next=notes-new'],
      ['/notes/new', '/login?next=notes-new'],
      ['/chat/', '/login'],
      ['/notes/newer/', '/login'],
    ])('from %s to %s', async (path, login) => {
      page.url = new URL(`http://localhost${path}`);
      const { AuthError } = await import('$lib/api');
      getMe.mockRejectedValue(new AuthError());

      render(Layout, { children });

      await waitFor(() => expect(target.href).toBe(login));
    });
  });
});

describe('global search shortcuts', () => {
  it.each([{ metaKey: true }, { ctrlKey: true }, {}])(
    'opens from the page with %j',
    async (modifiers) => {
      getMe.mockResolvedValue(person());
      render(Layout, { children });
      await screen.findByText('Alice');
      await fireEvent.keyDown(window, {
        key: Object.keys(modifiers).length ? 'k' : '/',
        ...modifiers,
      });
      expect(await screen.findByRole('dialog', { name: 'Search' })).toBeInTheDocument();
    },
  );
  it('leaves slash alone in editable targets and modified shortcuts', async () => {
    getMe.mockResolvedValue(person());
    render(Layout, { children });
    await screen.findByText('Alice');
    for (const tag of ['input', 'textarea', 'select', 'div']) {
      const field = document.createElement(tag);
      if (tag === 'div') field.setAttribute('contenteditable', 'true');
      document.body.appendChild(field);
      await fireEvent.keyDown(field, { key: '/' });
      expect(screen.queryByRole('dialog', { name: 'Search' })).toBeNull();
      field.remove();
    }
    await fireEvent.keyDown(window, { key: '/', ctrlKey: true });
    expect(screen.queryByRole('dialog', { name: 'Search' })).toBeNull();
  });
});

it('shows the recent searches of whoever the server names, not of the cached user', async () => {
  localStorage.setItem('istota.search.recent:bob', JSON.stringify(['recipes']));
  localStorage.setItem('istota.search.recent:alice', JSON.stringify(['mortgage']));
  online.set(false);
  getMe.mockRejectedValue(new TypeError('Failed to fetch'));
  readUser.mockResolvedValue(person('bob', 'Bob'));
  render(Layout, { children });
  await screen.findByText('Bob');
  await fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
  expect(await screen.findByRole('option', { name: 'recipes' })).toBeInTheDocument();

  getMe.mockResolvedValue(person('alice', 'Alice'));
  online.set(true);
  expect(await screen.findByRole('option', { name: 'mortgage' })).toBeInTheDocument();
  expect(screen.queryByRole('option', { name: 'recipes' })).toBeNull();
});

it('populates search from the signed-in user’s enabled modules before any query', async () => {
  const user = person();
  user.features.health = true;
  user.features.briefings = true;
  user.features.location = true;
  getMe.mockResolvedValue(user);
  render(Layout, { children });
  await screen.findByText('Alice');
  await fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
  const trigger = screen.getByRole('button', { name: /^Search sources(?: |$)/ });
  await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(trigger);
  expect(screen.getAllByRole('option').map((option) => option.textContent?.trim())).toEqual([
    'All',
    'Chats',
    'Rooms',
    'Memory',
    'Facts',
    'Briefings',
    'Health',
    'Location',
  ]);
});

describe('the setup route', () => {
  // The first-run setup page is served by a server with no `/api/me`, no
  // notifications and no connectivity probe to answer, so the layout must
  // render it bare and ask nothing first (web first-run setup, stage 6).
  const setupChild = createRawSnippet(() => ({ render: () => '<p>setup page</p>' }));

  it.each(['/setup', '/setup/', '/setup/?step=model', '/secret?token=abc', '/secret/'])(
    'renders %s bare, with no identity request and no shell',
    async (path) => {
      page.url = new URL(`http://localhost${path}`);
      getMe.mockResolvedValue(person());

      render(Layout, { children: setupChild });

      expect(await screen.findByText('setup page')).toBeInTheDocument();
      expect(screen.queryByText('Loading…')).toBeNull();
      expect(screen.queryByRole('navigation')).toBeNull();
      expect(screen.queryByText('Alice')).toBeNull();
      expect(getMe).not.toHaveBeenCalled();
      expect(startConnectivity).not.toHaveBeenCalled();
      expect(startNotificationPoll).not.toHaveBeenCalled();
    },
  );

  it.each(['/setupx/', '/secrets/'])(
    'still gates %s, which merely starts with the same letters',
    async (path) => {
      page.url = new URL(`http://localhost${path}`);
      getMe.mockResolvedValue(person());

      render(Layout, { children: setupChild });

      expect(await screen.findByText('Alice')).toBeInTheDocument();
      expect(getMe).toHaveBeenCalled();
    },
  );
});

it.each([true, false, undefined])(
  'shows Groups only with its navigation capability (%s)',
  async (visible) => {
    const user = person();
    user.features.groups = visible;
    getMe.mockResolvedValue(user);
    render(Layout, { children });
    await screen.findByText('Alice');
    expect(Boolean(screen.queryByRole('link', { name: 'Groups' }))).toBe(Boolean(visible));
    await fireEvent.keyDown(screen.getByRole('button', { name: 'Open menu' }), { key: 'Enter' });
    await waitFor(() => expect(screen.getByRole('menu')).toBeTruthy());
    expect(Boolean(screen.queryByRole('menuitem', { name: 'Groups' }))).toBe(Boolean(visible));
  },
);

it('puts Files before Groups in the nav and the menu', async () => {
  const user = person();
  user.features.groups = true;
  user.features.workspace = true;
  getMe.mockResolvedValue(user);
  render(Layout, { children });
  await screen.findByText('Alice');
  const links = screen.getAllByRole('link').map((a) => a.textContent?.trim());
  expect(links.indexOf('Files')).toBeGreaterThan(-1);
  expect(links.indexOf('Files')).toBeLessThan(links.indexOf('Groups'));
  expect(screen.getByRole('link', { name: 'Files' })).toHaveAttribute(
    'href',
    expect.stringMatching(/\/files$/),
  );
  await fireEvent.keyDown(screen.getByRole('button', { name: 'Open menu' }), { key: 'Enter' });
  await waitFor(() => expect(screen.getByRole('menu')).toBeTruthy());
  const items = screen.getAllByRole('menuitem').map((a) => a.textContent?.trim());
  expect(items.indexOf('Files')).toBeLessThan(items.indexOf('Groups'));
});

describe('navigation counts root ownership', () => {
  it('starts only for a live identity with the saved preference enabled', async () => {
    getMe.mockResolvedValue({ ...person(), show_nav_unread_badges: true });
    render(Layout, { children });
    await screen.findByText('Alice');
    expect(startNavUnreadPoll).toHaveBeenCalledWith('alice');
    cleanup();
    expect(stopNavUnreadPoll).toHaveBeenCalled();
  });

  it('treats a missing preference as disabled', async () => {
    getMe.mockResolvedValue(person());
    render(Layout, { children });
    await screen.findByText('Alice');
    expect(startNavUnreadPoll).not.toHaveBeenCalled();
  });

  it('does not poll for an enabled preference in a cached identity', async () => {
    online.set(false);
    getMe.mockRejectedValue(new TypeError('Failed to fetch'));
    readUser.mockResolvedValue({ ...person(), show_nav_unread_badges: true });
    render(Layout, { children });
    await screen.findByText('Alice');
    expect(startNavUnreadPoll).not.toHaveBeenCalled();
    getMe.mockResolvedValue({ ...person(), show_nav_unread_badges: true });
    online.set(true);
    await waitFor(() => expect(startNavUnreadPoll).toHaveBeenCalledWith('alice'));
  });

  it('does not restart a poll when an identity resolves after unmount', async () => {
    let finish!: (user: User) => void;
    getMe.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const mounted = render(Layout, { children });
    mounted.unmount();
    finish({ ...person(), show_nav_unread_badges: true });
    await Promise.resolve();
    expect(startNavUnreadPoll).not.toHaveBeenCalled();
  });

  it('clears the poll on authentication loss', async () => {
    const { AuthError } = await import('$lib/api');
    getMe.mockRejectedValue(new AuthError());
    render(Layout, { children });
    await waitFor(() => expect(forgetLastUserId).toHaveBeenCalled());
    expect(stopNavUnreadPoll).toHaveBeenCalled();
  });

  it('does not start on setup routes', async () => {
    page.url = new URL('http://localhost/setup/');
    render(Layout, { children });
    await Promise.resolve();
    expect(startNavUnreadPoll).not.toHaveBeenCalled();
  });
});

describe('navigation badge presentation', () => {
  it.each([0, null, 1, 99, 100, 108])(
    'renders exact labels for count %s in links and menu items',
    async (count) => {
      const user = { ...person(), show_nav_unread_badges: true };
      user.features.briefings = true;
      user.features.feeds = true;
      getMe.mockResolvedValue(user);
      navUnreadCounts.set({ chat: count, briefings: count, feeds: count });
      render(Layout, { children });
      await screen.findByText('Alice');
      await fireEvent.keyDown(screen.getByRole('button', { name: 'Open menu' }), { key: 'Enter' });
      await screen.findByRole('menu');
      for (const [section, noun] of [
        ['Chat', 'message'],
        ['Briefings', 'briefing'],
        ['Feeds', 'entry'],
      ]) {
        const plural = noun === 'entry' ? 'entries' : `${noun}s`;
        const label = count
          ? `${section}, ${count} unread ${count === 1 ? noun : plural}`
          : section;
        for (const role of ['link', 'menuitem']) {
          const link = screen.getByRole(role, { name: label });
          expect(link).toHaveAttribute(
            'href',
            expect.stringMatching(new RegExp(`/${section.toLowerCase()}$`)),
          );
          const pill = link.querySelector('.count-pill');
          if (count) {
            // The inline row shows a bare glyph; the menu keeps the numeric pill.
            if (role === 'link') {
              expect(pill).toHaveClass('mark');
              expect(pill).toHaveTextContent(/^$/);
            } else {
              expect(pill).toHaveTextContent(count > 99 ? '99+' : String(count));
            }
            expect(link).toHaveAttribute('title', label);
            expect(pill).toHaveAttribute('title', label);
            expect(link.closest('[aria-live]')).toBeNull();
          } else expect(pill).toBeNull();
        }
      }
      expect(
        screen.getByRole('button', { name: 'Open menu' }).querySelector('.count-pill'),
      ).toBeNull();
    },
  );

  it.each([false, undefined])('hides counts when the saved preference is %s', async (enabled) => {
    getMe.mockResolvedValue({ ...person(), show_nav_unread_badges: enabled });
    navUnreadCounts.set({ chat: 4, briefings: 2, feeds: 108 });
    render(Layout, { children });
    expect(await screen.findByRole('link', { name: 'Chat' })).not.toHaveTextContent('4');
  });

  it('keeps unavailable modules out of both navigation forms', async () => {
    getMe.mockResolvedValue({ ...person(), show_nav_unread_badges: true });
    navUnreadCounts.set({ chat: 4, briefings: 2, feeds: 108 });
    render(Layout, { children });
    await screen.findByRole('link', { name: 'Chat, 4 unread messages' });
    await fireEvent.keyDown(screen.getByRole('button', { name: 'Open menu' }), { key: 'Enter' });
    await screen.findByRole('menu');
    expect(screen.queryByRole('link', { name: /Briefings|Feeds/ })).toBeNull();
    expect(screen.queryByRole('menuitem', { name: /Briefings|Feeds/ })).toBeNull();
  });
});

describe('native push lifecycle', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });
  function installPush() {
    useAgent('IstotaApp/0.11.0');
    const plugin = {
      consumePendingOpen: vi.fn(async () => ({ open: null })),
      setBadge: vi.fn(async () => {}),
    };
    vi.stubGlobal('Capacitor', { Plugins: { IstotaPush: plugin } });
    return plugin;
  }
  it('waits for live authentication and releases the open listener at unmount', async () => {
    const plugin = installPush();
    let resolve!: (value: User) => void;
    getMe.mockImplementationOnce(
      () =>
        new Promise((r) => {
          resolve = r;
        }),
    );
    const mounted = render(Layout, { children });
    window.dispatchEvent(new Event('istotaPushOpen'));
    expect(plugin.consumePendingOpen).not.toHaveBeenCalled();
    resolve(person());
    await screen.findByText('Alice');
    expect(plugin.consumePendingOpen).toHaveBeenCalledTimes(1);
    window.dispatchEvent(new Event('istotaPushOpen'));
    expect(plugin.consumePendingOpen).toHaveBeenCalledTimes(2);
    mounted.unmount();
    window.dispatchEvent(new Event('istotaPushOpen'));
    expect(plugin.consumePendingOpen).toHaveBeenCalledTimes(2);
  });
  it('releases the native action open listener at unmount', async () => {
    useAgent('IstotaApp/0.13.0');
    const actions = {
      consumePendingOpen: vi.fn(async () => ({ open: null })),
      status: vi.fn(async () => ({ deviceId: 'phone', scopes: [], tokenRejected: false })),
      provision: vi.fn(async () => {}),
      forget: vi.fn(async () => {}),
    };
    vi.stubGlobal('Capacitor', { Plugins: { IstotaActions: actions } });
    getMe.mockResolvedValue(person());
    const mounted = render(Layout, { children });
    await screen.findByText('Alice');
    await waitFor(() => expect(actions.consumePendingOpen).toHaveBeenCalledTimes(1));
    window.dispatchEvent(new Event('istotaActionOpen'));
    expect(actions.consumePendingOpen).toHaveBeenCalledTimes(2);
    mounted.unmount();
    window.dispatchEvent(new Event('istotaActionOpen'));
    expect(actions.consumePendingOpen).toHaveBeenCalledTimes(2);
  });
  it('checks the push enrollment only after live authentication', async () => {
    const plugin = installPush();
    useAgent('IstotaApp/0.12.0');
    const permissions = vi.fn(async () => ({ permission: 'denied', registered: false }));
    vi.stubGlobal('Capacitor', {
      Plugins: { IstotaPush: { ...plugin, permissions }, IstotaConnection: {} },
    });
    let resolve!: (value: User) => void;
    getMe.mockImplementationOnce(
      () =>
        new Promise((r) => {
          resolve = r;
        }),
    );
    render(Layout, { children });
    expect(permissions).not.toHaveBeenCalled();
    resolve(person());
    await screen.findByText('Alice');
    expect(permissions).toHaveBeenCalledTimes(1);
  });
  it('leaves the badge and pending tap untouched with only an offline identity', async () => {
    const plugin = installPush();
    online.set(false);
    getMe.mockRejectedValue(new TypeError('Failed to fetch'));
    readUser.mockResolvedValue(person());
    render(Layout, { children });
    await screen.findByText('Alice');
    expect(plugin.consumePendingOpen).not.toHaveBeenCalled();
    expect(plugin.setBadge).not.toHaveBeenCalled();
  });
});

describe('the offline service worker', () => {
  // Only the app-bound shells can run one. The generic shell (0.12.0) picks its
  // server at runtime, has no worker, and must not be offered a registration.
  let register: ReturnType<typeof vi.fn>;
  beforeEach(() => {
    register = vi.fn(async () => ({}));
    Object.defineProperty(navigator, 'serviceWorker', {
      value: { register },
      configurable: true,
    });
  });
  afterEach(() => {
    Reflect.deleteProperty(navigator, 'serviceWorker');
  });

  it.each([
    [SHELL_UA, true],
    ['Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) IstotaApp/0.11.0', true],
    ['Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) IstotaApp/0.12.0', false],
    [BROWSER_UA, false],
  ])('%s registers: %s', async (ua, expected) => {
    useAgent(ua);
    getMe.mockResolvedValue(person());
    render(Layout, { children });
    await screen.findByText('Alice');
    expect(register).toHaveBeenCalledTimes(expected ? 1 : 0);
  });
});

describe('the reading preferences', () => {
  const size = () => document.documentElement.style.getPropertyValue('--reading-size');
  const reading = { font: 'system', spacing: 'normal', width: 'normal' } as const;
  let sizeAtFirstPaint: string | null;
  const child = createRawSnippet(() => ({
    render: () => '<p>a page</p>',
    setup: () => {
      sizeAtFirstPaint = size();
    },
  }));

  beforeEach(() => {
    sizeAtFirstPaint = null;
  });

  it('are in place before the first page is drawn', async () => {
    getMe.mockResolvedValue({ ...person(), reading: { ...reading, size_percent: 120 } });
    render(Layout, { children: child });
    await screen.findByText('a page');
    expect(sizeAtFirstPaint).toBe('1.2');
  });

  it('come from the cached record with no connection, another user having none of them', async () => {
    online.set(false);
    getMe.mockRejectedValue(new TypeError('Failed to fetch'));
    readUser.mockResolvedValue({
      ...person('bob', 'Bob'),
      reading: { ...reading, size_percent: 90 },
    });
    render(Layout, { children: child });
    await screen.findByText('a page');
    expect(sizeAtFirstPaint).toBe('0.9');

    cleanup();
    online.set(true);
    getMe.mockResolvedValue(person());
    render(Layout, { children: child });
    await screen.findByText('a page');
    expect(sizeAtFirstPaint).toBe('');
  });
});
