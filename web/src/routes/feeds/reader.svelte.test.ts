import { SearchDialog } from '$lib/components/search';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { get } from 'svelte/store';
import { tick } from 'svelte';
import {
  selectedFeedId,
  selectedCategoryId,
  markReadDelay,
  viewMode,
  showStarred,
  showUnseen,
} from '$lib/stores/feeds';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { clearNotices, currentNotice } from '@minot/ui/stores/notices';
import Page from './+page.svelte';
import { __history } from '../../../vitest-stubs/app-navigation';
import { page } from '../../../vitest-stubs/app-state.svelte';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
const invalidateNavUnreadCounts = vi.hoisted(() => vi.fn());
vi.mock('$lib/stores/navUnread', () => ({ invalidateNavUnreadCounts }));

beforeEach(() => {
  vi.clearAllMocks();
  // jsdom has none.
  Element.prototype.scrollIntoView = () => {};
  __history.reset('/istota/feeds/');
  selectedFeedId.set(0);
  selectedCategoryId.set(0);
  showStarred.set(false);
  clearNotices();
  vi.stubGlobal(
    'IntersectionObserver',
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  api.getFeeds.mockResolvedValue({
    entries: [
      {
        id: 1,
        title: 'A gallery',
        url: 'https://example.com/post',
        content: '<p>Gallery body</p>',
        images: ['/one.jpg', '/two.jpg'],
        duplicate_image_count: 0,
        embed_url: '',
        file_url: '',
        media_url: '',
        media_type: '',
        feed: { id: 1, title: 'Example feed', site_url: 'https://example.com', category: null },
        status: 'unread',
        starred: false,
        starred_at: '',
        published_at: '',
        created_at: '',
      },
    ],
    total: 2,
  } as never);
  api.updateEntriesStatus.mockResolvedValue(undefined);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  clearNotices();
});

async function open() {
  render(Page);
  await screen.findByText('Gallery body');
  const card = document.querySelector('.card-slot [role="button"]') as HTMLElement;
  card.focus();
  await fireEvent.keyDown(card, { key: 'Enter' });
  return { card, reader: screen.getByRole('dialog', { name: 'Example feed' }) };
}

it('opens a card, zooms an image and returns to the same reader and card', async () => {
  const { card, reader } = await open();
  const body = reader.querySelector('.ui-modal-body') as HTMLElement;
  body.scrollTop = 240;
  const image = reader.querySelector('.hero-img') as HTMLButtonElement;
  image.focus();
  await fireEvent.click(image);
  const zoom = screen.getByRole('dialog', { name: 'Image viewer' });
  await fireEvent.keyDown(zoom, { key: 'ArrowRight' });
  expect(zoom.querySelector('img')).toHaveAttribute('src', '/two.jpg');
  await fireEvent.keyDown(zoom, { key: 'Escape' });
  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Image viewer' })).toBeNull());
  expect(screen.getByRole('dialog', { name: 'Example feed' })).toBe(reader);
  expect(body.scrollTop).toBe(240);
  await waitFor(() => expect(image).toHaveFocus());
  expect(api.getFeeds).toHaveBeenCalledTimes(1);
  await fireEvent.keyDown(reader, { key: 'Escape' });
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  await waitFor(() => expect(card).toHaveFocus());
});

it('reports a failed next page once and keeps Next available for retry', async () => {
  const { reader } = await open();
  api.getFeeds.mockRejectedValueOnce(new Error('Offline'));
  await fireEvent.click(within(reader).getAllByRole('button', { name: 'Next post' })[0]);
  await waitFor(() => expect(get(currentNotice)?.message).toBe('Failed to load more feeds.'));
  expect(get(currentNotice)?.count).toBe(1);
  await waitFor(() =>
    expect(within(reader).getAllByRole('button', { name: 'Next post' })[0]).not.toBeDisabled(),
  );
  expect(within(reader).getByRole('heading', { name: 'A gallery' })).toBeTruthy();
});

it('ignores a previous feed pagination response after a selection change', async () => {
  const { reader } = await open();
  const firstPage = await api.getFeeds.mock.results[0].value;
  let finish!: (value: typeof firstPage) => void;
  api.getFeeds.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  await fireEvent.click(within(reader).getAllByRole('button', { name: 'Next post' })[0]);
  await waitFor(() => expect(api.getFeeds).toHaveBeenCalledTimes(2));
  await fireEvent.keyDown(reader, { key: 'Escape' });
  api.getFeeds.mockResolvedValue({
    entries: [{ ...firstPage.entries[0], id: 2, content: '<p>New feed body</p>' }],
    total: 1,
  });
  selectedFeedId.set(2);
  await screen.findByText('New feed body');
  finish({
    entries: [{ ...firstPage.entries[0], id: 3, content: '<p>Old feed page</p>' }],
    total: 2,
  });
  await tick();
  await tick();
  expect(screen.getByText('New feed body')).toBeTruthy();
  expect(screen.queryByText('Old feed page')).toBeNull();
});

it('keeps search typing and source-control shortcuts away from the feeds listener', async () => {
  await open();
  api.updateEntriesStatus.mockClear();
  api.updateEntryStarred.mockClear();
  render(SearchDialog, { open: true, userId: 'alice' });
  const input = screen.getByRole('combobox');
  input.focus();
  expect(input).toHaveFocus();
  await fireEvent.keyDown(input, { key: 'f' });
  await fireEvent.keyDown(input, { key: 'A', shiftKey: true });
  const source = screen.getByRole('button', { name: /^Search sources(?: |$)/ });
  source.focus();
  expect(source).toHaveFocus();
  await fireEvent.keyDown(source, { key: 'A', shiftKey: true });
  expect(api.updateEntriesStatus).not.toHaveBeenCalled();
  expect(api.updateEntryStarred).not.toHaveBeenCalled();
});

it('opens a loaded entry from its URL without fetching it again', async () => {
  __history.reset('/istota/feeds/?entry=1');
  render(Page);
  const reader = await screen.findByRole('dialog', { name: 'Example feed' });
  expect(within(reader).getByRole('heading', { name: 'A gallery' })).toBeTruthy();
  await fireEvent.keyDown(reader, { key: 'Escape' });
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(window.location.search).toBe('');
});

it('fetches an older search hit on same-route navigation without adding it to the list', async () => {
  render(Page);
  await screen.findByText('Gallery body');
  const first = (await api.getFeeds.mock.results[0].value).entries[0];
  api.getFeedEntry = vi
    .fn()
    .mockResolvedValue({ ...first, id: 90, title: 'Older article', content: '<p>Old body</p>' });
  window.history.replaceState(null, '', '/istota/feeds/?entry=90');
  page.url = new URL(window.location.href);
  page.state = {};
  const reader = await screen.findByRole('dialog', { name: 'Example feed' });
  expect(within(reader).getByRole('heading', { name: 'Older article' })).toBeTruthy();
  expect(api.getFeedEntry).toHaveBeenCalledWith(90);
  expect(document.querySelectorAll('.card-slot')).toHaveLength(1);
  expect(within(reader).getAllByRole('button', { name: 'Next post' })[0]).toBeDisabled();
});

it('ignores an older entry response after the URL target changes', async () => {
  render(Page);
  await screen.findByText('Gallery body');
  const first = (await api.getFeeds.mock.results[0].value).entries[0];
  let finish!: (entry: typeof first) => void;
  api.getFeedEntry = vi.fn().mockImplementation(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  window.history.replaceState(null, '', '/istota/feeds/?entry=90');
  page.url = new URL(window.location.href);
  page.state = {};
  await waitFor(() => expect(api.getFeedEntry).toHaveBeenCalledWith(90));
  window.history.replaceState(null, '', '/istota/feeds/?entry=1');
  page.url = new URL(window.location.href);
  await screen.findByRole('dialog', { name: 'Example feed' });
  finish({ ...first, id: 90, title: 'Stale article' });
  await tick();
  await tick();
  expect(screen.queryByRole('heading', { name: 'Stale article' })).toBeNull();
  expect(screen.getByRole('heading', { name: 'A gallery' })).toBeTruthy();
});

it.each([false, true])(
  'invalidates after the keyboard bulk read succeeds, failure=%s',
  async (fails) => {
    api.markAsRead.mockImplementation(async () => {
      if (fails) throw new Error('refused');
      return { status: 'ok', updated: 1 };
    });
    render(Page);
    await screen.findByText('Gallery body');
    invalidateNavUnreadCounts.mockClear();
    await fireEvent.keyDown(window, { key: 'A', shiftKey: true });
    await confirmMarkRead('every feed');
    await waitFor(() => expect(api.markAsRead).toHaveBeenCalledWith('all', { before_id: 1 }));
    if (fails)
      await waitFor(() => expect(get(currentNotice)?.message).toBe("Couldn't mark these as read."));
    expect(invalidateNavUnreadCounts).toHaveBeenCalledTimes(fails ? 0 : 1);
  },
);

async function confirmMarkRead(names: string) {
  const dialog = await screen.findByRole('dialog', { name: 'Mark all as read' });
  expect(dialog).toHaveTextContent(`entries in ${names} as read`);
  expect(api.markAsRead).not.toHaveBeenCalled();
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Mark all read' }));
}

it('Shift+A asks first, and Cancel marks nothing', async () => {
  render(Page);
  await screen.findByText('Gallery body');
  api.updateEntriesStatus.mockClear();
  await fireEvent.keyDown(window, { key: 'A', shiftKey: true });
  const dialog = await screen.findByRole('dialog', { name: 'Mark all as read' });
  expect(dialog).toHaveTextContent('every feed');
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(api.markAsRead).not.toHaveBeenCalled();
  expect(api.updateEntriesStatus).not.toHaveBeenCalled();
});

it('Shift+A asks nothing while the cards on screen are of the view before', async () => {
  render(Page);
  await screen.findByText('Gallery body');
  api.updateEntriesStatus.mockClear();
  api.getFeeds.mockRejectedValueOnce(new Error('Offline'));
  showStarred.set(true);
  await screen.findByText('Failed to load feeds');
  await fireEvent.keyDown(window, { key: 'A', shiftKey: true });
  await tick();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(api.updateEntriesStatus).not.toHaveBeenCalled();
});

it('Shift+A in the open reader asks nothing, since the question would be under it', async () => {
  const { reader } = await open();
  await fireEvent.keyDown(reader, { key: 'A', shiftKey: true });
  await tick();
  expect(screen.queryByRole('dialog', { name: 'Mark all as read' })).toBeNull();
  expect(api.markAsRead).not.toHaveBeenCalled();
});

it('Shift+A in a category view marks only that category', async () => {
  api.markAsRead.mockResolvedValue({ status: 'ok', updated: 1 } as never);
  selectedCategoryId.set(7);
  render(Page);
  await screen.findByText('Gallery body');
  await fireEvent.keyDown(window, { key: 'A', shiftKey: true });
  await confirmMarkRead('this category');
  expect(api.markAsRead).toHaveBeenCalledWith('category', { id: 7, before_id: 1 });
});

it('Shift+A in the Starred view marks only the unread entries on screen', async () => {
  const first = (await api.getFeeds()).entries[0];
  api.getFeeds.mockClear();
  api.getFeeds.mockResolvedValue({
    entries: [
      { ...first, id: 40, starred: true },
      { ...first, id: 12, starred: true, status: 'read', content: '<p>Read body</p>' },
      { ...first, id: 9, starred: true, content: '<p>Older body</p>' },
    ],
    total: 3,
  } as never);
  showStarred.set(true);
  render(Page);
  await screen.findByText('Older body');
  invalidateNavUnreadCounts.mockClear();
  await fireEvent.keyDown(window, { key: 'A', shiftKey: true });
  await confirmMarkRead('the starred posts on this page');
  expect(api.markAsRead).not.toHaveBeenCalled();
  expect(api.updateEntriesStatus).toHaveBeenCalledWith([40, 9], 'read');
  await waitFor(() => expect(invalidateNavUnreadCounts).toHaveBeenCalledTimes(1));
});

it.each([false, true])(
  'invalidates the persisted visible-entry batch, failure=%s',
  async (fails) => {
    const observers: { callback: IntersectionObserverCallback; node?: Element }[] = [];
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        record: (typeof observers)[number];
        constructor(callback: IntersectionObserverCallback) {
          this.record = { callback };
          observers.push(this.record);
        }
        observe(node: Element) {
          this.record.node = node;
        }
        unobserve() {}
        disconnect() {}
      },
    );
    render(Page);
    await screen.findByText('Gallery body');
    const card = observers.find((observer) => observer.node?.tagName === 'ARTICLE')!;
    vi.useFakeTimers();
    api.updateEntriesStatus.mockImplementation(async () => {
      if (fails) throw new Error('refused');
    });
    card.callback(
      [{ isIntersecting: true, intersectionRatio: 1 } as IntersectionObserverEntry],
      {} as IntersectionObserver,
    );
    await vi.advanceTimersByTimeAsync(get(markReadDelay) * 1000 + 3000);
    expect(api.updateEntriesStatus).toHaveBeenCalledWith([1], 'read');
    expect(invalidateNavUnreadCounts).toHaveBeenCalledTimes(fails ? 0 : 1);
  },
);

it('says the list is empty rather than drawing an empty grid and a 0 / 0 badge', async () => {
  api.getFeeds.mockResolvedValue({ entries: [], total: 0 } as never);
  render(Page);
  expect(await screen.findByText('No entries yet.')).toBeTruthy();
  expect(document.querySelector('.empty-state')).not.toBeNull();
  expect(document.querySelector('.card-slot')).toBeNull();
  expect(screen.queryByText('0 / 0')).toBeNull();
});

it('pages the unread view from the last card by its exact value and id', async () => {
  // ISSUE-1108: a whole-second cursor could not get past 50 entries sharing a
  // second, so the page sends the last card's own value and id instead.
  showUnseen.set(true);
  try {
    const first = (await api.getFeeds()) as { entries: Record<string, unknown>[] };
    api.getFeeds.mockClear();
    api.getFeeds.mockResolvedValue({
      entries: [{ ...first.entries[0], published_at: '2026-12-04T12:00:00.123456+00:00' }],
      total: 2,
    } as never);
    const { reader } = await open();
    await fireEvent.click(within(reader).getAllByRole('button', { name: 'Next post' })[0]);
    const paged = () =>
      api.getFeeds.mock.calls
        .map((call) => call[0] as Record<string, string>)
        .find((params) => params.after_value !== undefined);
    await waitFor(() => expect(paged()).toBeDefined());
    const params = paged()!;
    expect(params.after_value).toBe('2026-12-04T12:00:00.123456+00:00');
    expect(params.after_id).toBe('1');
    expect(params.before).toBeUndefined();
    expect(params.status).toBe('unread');
  } finally {
    showUnseen.set(false);
  }
});

it('opens the post from its picture in the grid, and zooms the picture in the list', async () => {
  viewMode.set('grid');
  render(Page);
  await screen.findByText('Gallery body');
  await fireEvent.click(document.querySelector('.card-image') as HTMLElement);
  const reader = screen.getByRole('dialog', { name: 'Example feed' });
  expect(screen.queryByRole('dialog', { name: 'Image viewer' })).toBeNull();
  await fireEvent.keyDown(reader, { key: 'Escape' });
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

  viewMode.set('list');
  await tick();
  await fireEvent.click(document.querySelector('.card-image') as HTMLElement);
  expect(screen.getByRole('dialog', { name: 'Image viewer' })).toBeTruthy();
  expect(screen.queryByRole('dialog', { name: 'Example feed' })).toBeNull();
  viewMode.set('grid');
});

it('opens a post in the list from its expand button alone, and closes onto the last one', async () => {
  const first = (await api.getFeeds()).entries[0];
  api.getFeeds.mockResolvedValue({
    entries: [first, { ...first, id: 2, title: 'Second', content: '<p>Second body</p>' }],
    total: 2,
  } as never);
  viewMode.set('list');
  try {
    render(Page);
    await fireEvent.click(await screen.findByText('Gallery body'));
    const card = document.querySelector('[data-entry-id="1"] > .card') as HTMLElement;
    await fireEvent.keyDown(card, { key: 'Enter' });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(card).not.toHaveAttribute('role');
    expect(card).not.toHaveAttribute('tabindex');

    await fireEvent.click(within(card).getByRole('button', { name: 'Open post' }));
    const reader = screen.getByRole('dialog', { name: 'Example feed' });
    await fireEvent.click(within(reader).getAllByRole('button', { name: 'Next post' })[0]);
    await fireEvent.keyDown(reader, { key: 'Escape' });
    await waitFor(() =>
      expect(document.querySelector('[data-entry-id="2"] .expand-btn')).toHaveFocus(),
    );
  } finally {
    viewMode.set('grid');
  }
});

it('follows the reader in the URL and closes onto the card last read', async () => {
  const first = (await api.getFeeds()).entries[0];
  api.getFeeds.mockResolvedValue({
    entries: [first, { ...first, id: 2, title: 'Second', content: '<p>Second body</p>' }],
    total: 2,
  } as never);
  api.updateEntryStarred.mockResolvedValue(undefined);
  const { reader } = await open();
  await fireEvent.click(within(reader).getAllByRole('button', { name: 'Next post' })[0]);
  expect(window.location.search).toBe('?entry=2');
  await fireEvent.keyDown(reader, { key: 'f' });
  expect(api.updateEntryStarred.mock.calls).toEqual([[2, true]]);
  await fireEvent.keyDown(reader, { key: 'Escape' });
  await waitFor(() => expect(document.querySelector('[data-entry-id="2"] > .card')).toHaveFocus());
  expect(window.location.search).toBe('');
});
