/** What a click on each part of a feed card does, and when the card is seen. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import type { FeedEntry } from '$lib/api';
import { markReadDelay } from '$lib/stores/feeds';
import FeedCard from './FeedCard.svelte';

let see: (entry: Partial<IntersectionObserverEntry>) => void;

beforeEach(() => {
  vi.stubGlobal(
    'IntersectionObserver',
    class {
      constructor(callback: IntersectionObserverCallback) {
        see = (e) => callback([e as IntersectionObserverEntry], {} as IntersectionObserver);
      }
      observe() {}
      disconnect() {}
    },
  );
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const entry = {
  id: 1,
  title: 'A post title',
  url: 'https://example.com/post',
  content: '<p>Body copy with <a href="https://example.com/else">a link</a>.</p>',
  images: ['https://example.com/a.jpg'],
  duplicate_image_count: 0,
  embed_url: '',
  file_url: '',
  media_url: '',
  media_type: '',
  feed: { id: 1, title: 'Example feed', site_url: 'https://example.com', category: null as never },
  status: 'unread',
  starred: false,
  starred_at: '',
  published_at: '2026-07-26T10:00:00Z',
  created_at: '2026-07-26T10:00:00Z',
} as FeedEntry;

it('opens the post once from the picture, the title and the expand button', async () => {
  const onOpen = vi.fn();
  render(FeedCard, { entry, onOpen });
  await fireEvent.click(document.querySelector('.card-image') as HTMLElement);
  expect(onOpen).toHaveBeenCalledTimes(1);
  await fireEvent.click(screen.getByText('A post title'));
  expect(onOpen).toHaveBeenCalledTimes(2);
  await fireEvent.click(document.querySelector('.meta [aria-label="Open post"]') as HTMLElement);
  expect(onOpen).toHaveBeenCalledTimes(3);
});

it('opens a link in the text beside the app and leaves the post closed', async () => {
  const onOpen = vi.fn();
  render(FeedCard, { entry, onOpen });
  const link = screen.getByRole('link', { name: 'a link' });
  link.addEventListener('click', (e) => e.preventDefault());
  await fireEvent.click(link);
  expect(link).toHaveAttribute('target', '_blank');
  expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  expect(onOpen).not.toHaveBeenCalled();
});

it.each([
  ['half a card', 0.5, 200, true],
  ['half a screen of a very tall card', 0.04, 500, true],
  ['the edge of a card', 0.1, 40, false],
])('counts %s as seen: ratio %s, %spx', async (_, intersectionRatio, height, seen) => {
  vi.useFakeTimers();
  const onViewed = vi.fn();
  render(FeedCard, { entry, onViewed });
  see({
    isIntersecting: true,
    intersectionRatio,
    intersectionRect: { height } as DOMRectReadOnly,
    rootBounds: { height: 800 } as DOMRectReadOnly,
  });
  let delay = 0;
  markReadDelay.subscribe((value) => (delay = value))();
  await vi.advanceTimersByTimeAsync(delay * 1000 + 10);
  expect(onViewed).toHaveBeenCalledTimes(seen ? 1 : 0);
});
