/**
 * The places sidebar: the Nearby and Not visited chips, the counts they
 * change, the empty states they can leave, and the search that suspends them.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createRawSnippet } from 'svelte';
import { get } from 'svelte/store';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { Place, PlacesAnchor } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

import { deletePlace, getLocationPlaces, getPlaceStats, updatePlace } from '$lib/api';
import { clearNotices, currentNotice } from '@minot/ui/stores/notices';
import {
  locationPlaces,
  locationPlacesNearby,
  mapFlyTo,
  locationPlacesUnvisited,
  onPlaceDeselect,
  onPlaceMove,
  onPlaceSelect,
  placesAnchor,
  placesQuery,
  selectedPlaceId,
} from '$lib/stores/location';
import Layout from './+layout.svelte';

const ANCHOR: PlacesAnchor = {
  lat: 52.23,
  lon: 21.01,
  timestamp: new Date().toISOString(),
  source: 'last_fix',
};

function place(id: number, name: string, extra: Partial<Place> = {}): Place {
  return {
    id,
    name,
    lat: id,
    lon: id,
    radius_meters: 100,
    category: 'other',
    notes: null,
    visit_count: 0,
    ...extra,
  };
}

const PLACES: Place[] = [
  place(1, 'Corner Cafe', { category: 'cafe', distance_m: 400, visit_count: 3 }),
  place(2, 'Harbour Bakery', { category: 'bakery', distance_m: 12_000 }),
  place(3, 'Lake Cabin', { category: 'lodging', distance_m: 90_000 }),
  place(4, 'Ramen Hut', {
    category: 'restaurant',
    distance_m: 9_000_000,
    visit_count: 1,
    notes: 'Two doors down from the cafe',
  }),
];

const children = createRawSnippet(() => ({ render: () => '<div></div>' }));

function serve(places: Place[], anchor: PlacesAnchor | null) {
  vi.mocked(getLocationPlaces).mockResolvedValue({ places, anchor });
}

async function open(places: Place[] = PLACES, anchor: PlacesAnchor | null = ANCHOR) {
  serve(places, anchor);
  const view = render(Layout, { props: { children } });
  await waitFor(() => expect(get(locationPlaces)).toHaveLength(places.length));
  return view;
}

function rowNames(container: HTMLElement): string[] {
  return [...container.querySelectorAll('[data-place-id]')].map(
    (el) => el.querySelector('.ui-list-row-label')?.textContent?.trim() ?? '',
  );
}

const searchBox = () => screen.getByRole('searchbox', { name: 'Search places' });

beforeEach(() => {
  localStorage.clear();
  locationPlaces.set([]);
  placesAnchor.set(null);
  placesQuery.set('');
  selectedPlaceId.set(null);
  locationPlacesNearby.set(true);
  locationPlacesUnvisited.set(false);
  vi.mocked(getPlaceStats).mockResolvedValue({
    place_id: 0,
    total_visits: 0,
    first_visit: null,
    last_visit: null,
    avg_duration_min: null,
    total_duration_min: null,
    longest_visit_min: null,
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

// ISSUE-1402: both failures were swallowed, so the place stayed or the pin went
// back with nothing said.
describe('a place that cannot be changed', () => {
  beforeEach(() => clearNotices());
  afterEach(() => clearNotices());

  async function deleteCafe() {
    await open();
    get(onPlaceSelect)?.(PLACES[0]);
    await fireEvent.click(await screen.findByRole('button', { name: 'Edit place' }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Delete' }));
    const dialog = await screen.findByRole('dialog', { name: 'Delete place' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  }

  it('says that a delete failed and keeps the place', async () => {
    vi.mocked(deletePlace).mockRejectedValue(new Error('offline'));
    await deleteCafe();
    await waitFor(() => expect(get(currentNotice)?.message).toBe("Couldn't delete Corner Cafe."));
    expect(get(locationPlaces)).toHaveLength(PLACES.length);
  });

  it('drops a deleted place even when the list cannot be read again', async () => {
    vi.mocked(deletePlace).mockImplementation(async () => {
      vi.mocked(getLocationPlaces).mockRejectedValue(new Error('offline'));
      return { status: 'ok' } as never;
    });
    await deleteCafe();
    await waitFor(() => expect(get(locationPlaces).map((p) => p.id)).toEqual([2, 3, 4]));
    expect(get(currentNotice)).toBeNull();
  });

  it('says that a move failed', async () => {
    vi.mocked(updatePlace).mockRejectedValue(new Error('offline'));
    await open();
    await get(onPlaceMove)?.(1, 5, 5);
    await waitFor(() => expect(get(currentNotice)?.message).toBe("Couldn't move the place."));
  });
});

describe('category groups', () => {
  const cafes = () => screen.findByRole('button', { name: /^cafe/ });

  it('stay collapsed on the next visit, though a place picked on the map opened one', async () => {
    const first = await open();
    await fireEvent.click(await cafes());
    expect(rowNames(first.container)).toEqual(['Harbour Bakery']);
    cleanup();

    const second = await open();
    expect(rowNames(second.container)).toEqual(['Harbour Bakery']);
    get(onPlaceSelect)?.(PLACES[0]);
    await waitFor(() =>
      expect(rowNames(second.container)).toEqual(['Harbour Bakery', 'Corner Cafe']),
    );
    cleanup();
    selectedPlaceId.set(null);

    const third = await open();
    expect(await cafes()).toHaveAttribute('aria-expanded', 'false');
    expect(rowNames(third.container)).toEqual(['Harbour Bakery']);
  });
});

describe('places filters', () => {
  it('lists the nearby places with their distances and counts them against all', async () => {
    const { container } = await open();

    expect(await screen.findByText('Places · 2 of 4')).toBeInTheDocument();
    expect(rowNames(container)).toEqual(['Harbour Bakery', 'Corner Cafe']);
    expect(screen.getByText('400 m')).toBeInTheDocument();
    expect(screen.getByText('12 km')).toBeInTheDocument();
    expect(screen.getByText(/Within 50 km of your last position/)).toBeInTheDocument();
    expect(getLocationPlaces).toHaveBeenCalledWith({ near: 'last' });
  });

  it('narrows to places never visited', async () => {
    const { container } = await open();
    await fireEvent.click(screen.getByRole('button', { name: 'Not visited' }));

    expect(get(locationPlacesUnvisited)).toBe(true);
    expect(rowNames(container)).toEqual(['Harbour Bakery']);
    expect(screen.getByText('Places · 1 of 4')).toBeInTheDocument();
  });

  it('disables Nearby with no tracker position and lists every place', async () => {
    const plain = PLACES.map(({ distance_m: _d, ...p }) => p);
    const { container } = await open(plain, null);

    const nearby = screen.getByRole('button', { name: 'Nearby' });
    expect(nearby).toBeDisabled();
    expect(nearby).toHaveAttribute('title', 'No tracker position yet');
    expect(rowNames(container)).toHaveLength(4);
    expect(screen.queryByText(/ of 4/)).not.toBeInTheDocument();
    expect(screen.queryByText('400 m')).not.toBeInTheDocument();
  });

  it('says when nothing is within the radius, and Show all turns both filters off', async () => {
    const far = PLACES.filter((p) => (p.distance_m ?? 0) > 50_000);
    locationPlacesUnvisited.set(true);
    const { container } = await open(far);

    expect(screen.getByText('No places within 50 km')).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Show all' }));

    expect(get(locationPlacesNearby)).toBe(false);
    expect(get(locationPlacesUnvisited)).toBe(false);
    expect(rowNames(container)).toEqual(['Lake Cabin', 'Ramen Hut']);
  });

  it('names the visited filter when the nearby places have all been visited', async () => {
    locationPlacesUnvisited.set(true);
    await open(PLACES.filter((p) => p.visit_count > 0));

    expect(screen.getByText('All nearby places visited')).toBeInTheDocument();
  });
});

describe('places search', () => {
  it('lists every match flat in rank order and suspends the chips', async () => {
    const { container } = await open();
    await fireEvent.input(searchBox(), { target: { value: 'cafe' } });

    // A name match ranks above a notes-only match, whatever the radius says.
    expect(rowNames(container)).toEqual(['Corner Cafe', 'Ramen Hut']);
    expect(container.querySelector('.cat-group')).toBeNull();
    expect(screen.getByText('restaurant')).toBeInTheDocument();
    expect(screen.getByText('Places · 2 of 4')).toBeInTheDocument();
    expect(screen.getByText('Searching all places')).toBeInTheDocument();
    for (const name of ['Nearby', 'Not visited']) {
      const chip = screen.getByRole('button', { name });
      expect(chip).toBeDisabled();
      expect(chip).toHaveAttribute('title', 'Search looks through all places');
    }
    expect(get(locationPlacesNearby)).toBe(true);
  });

  it('says when nothing matches', async () => {
    await open();
    await fireEvent.input(searchBox(), { target: { value: 'zzz' } });

    expect(screen.getByText('No places match “zzz”')).toBeInTheDocument();
  });

  it('opens the top result on Enter', async () => {
    await open();
    await fireEvent.input(searchBox(), { target: { value: 'ramen' } });
    await fireEvent.keyDown(searchBox(), { key: 'Enter' });

    await waitFor(() => expect(getPlaceStats).toHaveBeenCalledWith(4));
    expect(get(selectedPlaceId)).toBe(4);
  });

  it('restores the grouped, filtered list when cleared', async () => {
    const { container } = await open();
    await fireEvent.input(searchBox(), { target: { value: 'ramen' } });
    expect(rowNames(container)).toEqual(['Ramen Hut']);

    await fireEvent.click(screen.getByRole('button', { name: 'Clear' }));

    expect(get(placesQuery)).toBe('');
    expect(rowNames(container)).toEqual(['Harbour Bakery', 'Corner Cafe']);
    expect(container.querySelector('.cat-group')).not.toBeNull();
    expect(screen.getByRole('button', { name: 'Nearby' })).toBeEnabled();
  });

  it('clears on Escape', async () => {
    await open();
    await fireEvent.input(searchBox(), { target: { value: 'ramen' } });
    await fireEvent.keyDown(searchBox(), { key: 'Escape' });

    expect(get(placesQuery)).toBe('');
  });
});

describe('selecting a place on the map', () => {
  const scrollIntoView = vi.fn();

  beforeEach(() => {
    Object.defineProperty(Element.prototype, 'scrollIntoView', {
      value: scrollIntoView,
      configurable: true,
      writable: true,
    });
  });

  afterEach(() => {
    delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
  });

  it('opens its stats, opens its collapsed group and scrolls its row into view', async () => {
    const { container } = await open();
    const group = screen.getByRole('button', { name: /^cafe/ });
    await fireEvent.click(group);
    expect(group).toHaveAttribute('aria-expanded', 'false');
    expect(rowNames(container)).toEqual(['Harbour Bakery']);

    get(onPlaceSelect)?.(PLACES[0]);

    await waitFor(() => expect(getPlaceStats).toHaveBeenCalledWith(1));
    expect(get(selectedPlaceId)).toBe(1);
    expect(group).toHaveAttribute('aria-expanded', 'true');
    expect(await screen.findByText('No visits recorded')).toBeInTheDocument();
    const row = container.querySelector('[data-place-id="1"]');
    await waitFor(() => expect(scrollIntoView).toHaveBeenCalledTimes(1));
    expect(scrollIntoView.mock.contexts[0]).toBe(row);
    expect(scrollIntoView).toHaveBeenCalledWith(expect.objectContaining({ block: 'nearest' }));
  });

  it('closes the stats when the empty map is clicked', async () => {
    await open();
    get(onPlaceSelect)?.(PLACES[1]);
    expect(await screen.findByText('No visits recorded')).toBeInTheDocument();

    get(onPlaceDeselect)?.();

    await waitFor(() => expect(screen.queryByText('No visits recorded')).not.toBeInTheDocument());
    expect(get(selectedPlaceId)).toBeNull();
  });

  it('leaves the map where it is for a map click, and toggles like a row', async () => {
    const fly = vi.fn();
    mapFlyTo.set(fly);
    await open();
    get(onPlaceSelect)?.(PLACES[1], { fromMap: true });
    expect(await screen.findByText('No visits recorded')).toBeInTheDocument();
    expect(fly).not.toHaveBeenCalled();

    get(onPlaceSelect)?.(PLACES[1], { fromMap: true });
    await waitFor(() => expect(get(selectedPlaceId)).toBeNull());
    mapFlyTo.set(undefined);
  });

  it('moves the map to a deep-linked place and keeps it open when asked again', async () => {
    const fly = vi.fn();
    mapFlyTo.set(fly);
    await open();
    get(onPlaceSelect)?.(PLACES[1]);
    await waitFor(() => expect(get(selectedPlaceId)).toBe(PLACES[1].id));
    expect(fly).toHaveBeenCalledWith(PLACES[1].lat, PLACES[1].lon, 15);

    get(onPlaceSelect)?.(PLACES[1]);
    await Promise.resolve();
    expect(get(selectedPlaceId)).toBe(PLACES[1].id);
    mapFlyTo.set(undefined);
  });

  it('opens the drawer for a map click where the sidebar is a drawer', async () => {
    const matchMedia = vi.fn((query: string) => ({
      matches: query.includes('max-width'),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }));
    vi.stubGlobal('matchMedia', matchMedia);
    try {
      await open();
      const toggle = screen.getByRole('button', { name: /Open Places/ });
      expect(toggle).toHaveAttribute('aria-expanded', 'false');
      get(onPlaceSelect)?.(PLACES[0], { fromMap: true });
      await waitFor(() => expect(toggle).toHaveAttribute('aria-expanded', 'true'));
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('clears both handlers when the layout goes away', async () => {
    const view = await open();
    expect(get(onPlaceSelect)).toBeTypeOf('function');
    view.unmount();
    expect(get(onPlaceSelect)).toBeUndefined();
    expect(get(onPlaceDeselect)).toBeUndefined();
  });
});
