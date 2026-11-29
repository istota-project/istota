/**
 * What the location sidebar and map show: the nearby and not-visited toggles,
 * the search that suspends them, and the selected place every branch keeps so
 * an open stats panel never loses its marker.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { Place, PlacesAnchor } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

const persisted = vi.hoisted(() => {
  const store = new Map<string, string>();
  return {
    store,
    loadSetting: vi.fn((key: string, fallback: unknown) =>
      store.has(key) ? JSON.parse(store.get(key) as string) : fallback,
    ),
    saveSetting: vi.fn((key: string, value: unknown) => {
      store.set(key, JSON.stringify(value));
    }),
  };
});
vi.mock('@minot/ui/ui/persisted', () => persisted);

const ANCHOR: PlacesAnchor = {
  lat: 52.23,
  lon: 21.01,
  timestamp: '2026-03-16T20:00:00+00:00',
  source: 'last_fix',
};

function place(id: number, name: string, extra: Partial<Place> = {}): Place {
  return {
    id,
    name,
    lat: 0,
    lon: 0,
    radius_meters: 100,
    category: '',
    notes: null,
    visit_count: 0,
    ...extra,
  };
}

// Distances straddle LOCAL_RADIUS_KM: the boundary place is kept, a metre past it is not.
const PLACES: Place[] = [
  place(1, 'Cafe Near', { category: 'cafe', distance_m: 400, visit_count: 3 }),
  place(2, 'Boundary Bakery', { category: 'bakery', distance_m: 50_000 }),
  place(3, 'Just Past', { category: 'shop', distance_m: 50_001 }),
  place(4, 'Ramen Far', { category: 'restaurant', distance_m: 9_000_000, visit_count: 1 }),
];

async function load() {
  vi.resetModules();
  const mod = await import('./location');
  mod.locationPlaces.set(PLACES);
  mod.placesAnchor.set(ANCHOR);
  return mod;
}

const names = (places: Place[]) => places.map((p) => p.name);

beforeEach(() => {
  persisted.store.clear();
  persisted.loadSetting.mockClear();
  persisted.saveSetting.mockClear();
  api.getLocationPlaces.mockReset();
});

describe('persisted toggles', () => {
  it('default to nearby on and not-visited off', async () => {
    const mod = await load();
    expect(get(mod.locationPlacesNearby)).toBe(true);
    expect(get(mod.locationPlacesUnvisited)).toBe(false);
  });

  it('read what the browser stored', async () => {
    persisted.store.set('locationPlacesNearby', 'false');
    persisted.store.set('locationPlacesUnvisited', 'true');
    const mod = await load();
    expect(get(mod.locationPlacesNearby)).toBe(false);
    expect(get(mod.locationPlacesUnvisited)).toBe(true);
  });

  it('fall back to the default on a stored value that is not a boolean', async () => {
    persisted.store.set('locationPlacesNearby', '"yes"');
    persisted.store.set('locationPlacesUnvisited', '1');
    const mod = await load();
    expect(get(mod.locationPlacesNearby)).toBe(true);
    expect(get(mod.locationPlacesUnvisited)).toBe(false);
  });

  it('write each change through saveSetting', async () => {
    const mod = await load();
    persisted.saveSetting.mockClear();
    mod.locationPlacesNearby.set(false);
    mod.locationPlacesUnvisited.set(true);
    expect(persisted.saveSetting).toHaveBeenCalledWith('locationPlacesNearby', false);
    expect(persisted.saveSetting).toHaveBeenCalledWith('locationPlacesUnvisited', true);
  });
});

describe('visiblePlaces without a query', () => {
  it('keeps places within the radius when nearby is on, the boundary included', async () => {
    const mod = await load();
    expect(names(get(mod.visiblePlaces))).toEqual(['Cafe Near', 'Boundary Bakery']);
  });

  it('keeps every place when nearby is off', async () => {
    const mod = await load();
    mod.locationPlacesNearby.set(false);
    expect(names(get(mod.visiblePlaces))).toEqual(names(PLACES));
  });

  it('ignores nearby when there is no anchor', async () => {
    const mod = await load();
    mod.placesAnchor.set(null);
    mod.locationPlaces.set(PLACES.map(({ distance_m: _, ...rest }) => rest));
    expect(names(get(mod.visiblePlaces))).toEqual(names(PLACES));
  });

  it('keeps only never-visited places when not-visited is on', async () => {
    const mod = await load();
    mod.locationPlacesNearby.set(false);
    mod.locationPlacesUnvisited.set(true);
    expect(names(get(mod.visiblePlaces))).toEqual(['Boundary Bakery', 'Just Past']);
  });

  it('applies both toggles together', async () => {
    const mod = await load();
    mod.locationPlacesUnvisited.set(true);
    expect(names(get(mod.visiblePlaces))).toEqual(['Boundary Bakery']);
  });

  it('keeps the selected place even when the filters would drop it', async () => {
    const mod = await load();
    mod.locationPlacesUnvisited.set(true);
    mod.selectedPlaceId.set(4);
    expect(names(get(mod.visiblePlaces))).toEqual(['Boundary Bakery', 'Ramen Far']);
    mod.selectedPlaceId.set(null);
    expect(names(get(mod.visiblePlaces))).toEqual(['Boundary Bakery']);
  });
});

describe('visiblePlaces and placeSearchResults with a query', () => {
  it('searches every place, ignoring both toggles', async () => {
    const mod = await load();
    mod.locationPlacesUnvisited.set(true);
    mod.placesQuery.set('ramen');
    expect(names(get(mod.visiblePlaces))).toEqual(['Ramen Far']);
    expect(get(mod.placeSearchResults)).toEqual({ active: true, results: [PLACES[3]] });
  });

  it('keeps the selected place on the map but not in the results', async () => {
    const mod = await load();
    mod.selectedPlaceId.set(1);
    mod.placesQuery.set('ramen');
    expect(names(get(mod.visiblePlaces))).toEqual(['Ramen Far', 'Cafe Near']);
    expect(names(get(mod.placeSearchResults).results)).toEqual(['Ramen Far']);
  });

  it('lists a selected place that matches once, in rank order', async () => {
    const mod = await load();
    mod.selectedPlaceId.set(4);
    mod.placesQuery.set('ramen');
    expect(names(get(mod.visiblePlaces))).toEqual(['Ramen Far']);
  });

  it('is active with no results on a miss', async () => {
    const mod = await load();
    mod.placesQuery.set('zzz');
    expect(get(mod.visiblePlaces)).toEqual([]);
    expect(get(mod.placeSearchResults)).toEqual({ active: true, results: [] });
  });

  it.each(['', '   ', '- * ()'])('leaves the toggles in charge for %j', async (query) => {
    const mod = await load();
    mod.placesQuery.set(query);
    expect(get(mod.placeSearchResults)).toEqual({ active: false, results: [] });
    expect(names(get(mod.visiblePlaces))).toEqual(['Cafe Near', 'Boundary Bakery']);
  });
});

describe('reloadPlaces', () => {
  it('asks for distances from the last fix and stores places and anchor', async () => {
    const mod = await load();
    mod.placesAnchor.set(null);
    api.getLocationPlaces.mockResolvedValue({ places: PLACES.slice(0, 2), anchor: ANCHOR });
    await mod.reloadPlaces();
    expect(api.getLocationPlaces).toHaveBeenCalledWith({ near: 'last' });
    expect(names(get(mod.locationPlaces))).toEqual(['Cafe Near', 'Boundary Bakery']);
    expect(get(mod.placesAnchor)).toEqual(ANCHOR);
  });

  it('stores a null anchor when the server has no fix', async () => {
    const mod = await load();
    api.getLocationPlaces.mockResolvedValue({ places: PLACES, anchor: null });
    await mod.reloadPlaces();
    expect(get(mod.placesAnchor)).toBeNull();
  });

  it('keeps the previous places and anchor when the request fails', async () => {
    const mod = await load();
    api.getLocationPlaces.mockRejectedValue(new Error('offline'));
    await expect(mod.reloadPlaces()).rejects.toThrow('offline');
    expect(get(mod.locationPlaces)).toEqual(PLACES);
    expect(get(mod.placesAnchor)).toEqual(ANCHOR);
  });
});
