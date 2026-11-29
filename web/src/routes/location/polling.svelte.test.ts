import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { DaySummary, LocationPing } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

const flyTo = vi.hoisted(() => vi.fn());
// The props object the page handed the map; its getters read the page's current values.
const mapProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock('$lib/components/location/LocationMap.svelte', () => ({
  default: (_anchor: unknown, props: Record<string, unknown>) => {
    mapProps.current = props;
    return { flyTo };
  },
}));

import { getDaySummary, getLocationCurrent, getLocationPings } from '$lib/api';
import Page from './+page.svelte';
import { get } from 'svelte/store';
import {
  locationPlaces,
  locationPlacesNearby,
  locationPlacesUnvisited,
  onPlaceDeselect,
  onPlaceSelect,
  placesAnchor,
  placesQuery,
  selectedPlaceId,
} from '$lib/stores/location';
import { page } from '../../../vitest-stubs/app-state.svelte';
import { __history } from '../../../vitest-stubs/app-navigation';

const PING: LocationPing = {
  timestamp: '2026-09-01T00:00:00Z',
  lat: 34,
  lon: -118,
  altitude: null,
  accuracy: 5,
  place: 'Home',
  speed: 0,
  battery: 0.8,
  activity_type: 'stationary',
  source: 'overland',
};

function summary(date: string, stops = 0): DaySummary {
  return {
    date,
    timezone: 'America/Los_Angeles',
    ping_count: stops,
    transit_pings: stops ? 2 : 0,
    stops: stops
      ? [
          {
            type: 'stop',
            location: 'Home',
            location_source: 'place',
            arrived: `${date}T00:00:00Z`,
            departed: `${date}T00:10:00Z`,
            ping_count: 1,
            lat: PING.lat,
            lon: PING.lon,
          },
        ]
      : [],
    activities: [],
  };
}

beforeEach(() => {
  __history.reset('/istota/location/');
  locationPlaces.set([]);
  placesAnchor.set(null);
  placesQuery.set('');
  locationPlacesNearby.set(true);
  locationPlacesUnvisited.set(false);
  selectedPlaceId.set(null);
  onPlaceSelect.set(undefined);
  onPlaceDeselect.set(undefined);
  mapProps.current = null;
  vi.useFakeTimers();
  vi.setSystemTime(new Date(2026, 7, 31, 23, 59, 30));
  vi.mocked(getLocationCurrent).mockResolvedValue({ last_ping: null, current_visit: null });
  vi.mocked(getLocationPings).mockResolvedValue({ pings: [], count: 0 });
  vi.mocked(getDaySummary).mockResolvedValue(summary('2026-08-31'));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe('location polling', () => {
  it('refreshes the whole view and rolls the date over at midnight', async () => {
    render(Page);

    await waitFor(() => expect(getLocationCurrent).toHaveBeenCalledTimes(1));
    expect(getLocationPings).toHaveBeenLastCalledWith({ date: '2026-08-31' });
    expect(getDaySummary).toHaveBeenLastCalledWith('2026-08-31');

    vi.mocked(getLocationPings).mockResolvedValueOnce({ pings: [PING], count: 1 });
    vi.mocked(getDaySummary).mockResolvedValueOnce(summary('2026-09-01', 1));
    await vi.advanceTimersByTimeAsync(60_000);

    expect(getLocationCurrent).toHaveBeenCalledTimes(2);
    expect(getLocationPings).toHaveBeenCalledTimes(2);
    expect(getLocationPings).toHaveBeenLastCalledWith({ date: '2026-09-01' });
    expect(getDaySummary).toHaveBeenCalledTimes(2);
    expect(getDaySummary).toHaveBeenLastCalledWith('2026-09-01');
    expect(screen.getByText('1 pings')).toBeInTheDocument();
    expect(screen.getByText('1 stops')).toBeInTheDocument();
    expect(screen.getByText('2 transit')).toBeInTheDocument();
  });

  it('applies successful poll results when one endpoint fails', async () => {
    render(Page);
    await waitFor(() => expect(getLocationCurrent).toHaveBeenCalledTimes(1));

    vi.mocked(getLocationCurrent).mockResolvedValueOnce({ last_ping: PING, current_visit: null });
    vi.mocked(getLocationPings).mockResolvedValueOnce({ pings: [PING], count: 1 });
    vi.mocked(getDaySummary).mockRejectedValueOnce(new Error('summary unavailable'));
    await vi.advanceTimersByTimeAsync(60_000);

    expect(screen.getByText('Home')).toBeInTheDocument();
    expect(screen.getByText('1 pings')).toBeInTheDocument();
    expect(screen.queryByText('Failed to load location data')).not.toBeInTheDocument();
  });

  it('does not start another poll while one is still running', async () => {
    const pending = new Promise<never>(() => {});
    vi.mocked(getLocationCurrent).mockReturnValue(pending);
    vi.mocked(getLocationPings).mockReturnValue(pending);
    vi.mocked(getDaySummary).mockReturnValue(pending);

    render(Page);
    expect(getLocationCurrent).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(60_000);

    expect(getLocationCurrent).toHaveBeenCalledTimes(1);
    expect(getLocationPings).toHaveBeenCalledTimes(1);
    expect(getDaySummary).toHaveBeenCalledTimes(1);
  });
});

it('selects search places after the list loads and on same-route navigation', async () => {
  vi.useRealTimers();
  __history.reset('/istota/location/?place=2');
  render(Page);
  await waitFor(() => expect(getLocationCurrent).toHaveBeenCalledTimes(1));
  locationPlaces.set([
    { id: 1, name: 'Alpha', lat: 0, lon: 0, radius_meters: 100, category: '', visit_count: 0 },
    { id: 2, name: 'Beta', lat: 1, lon: 1, radius_meters: 100, category: '', visit_count: 0 },
  ]);
  await waitFor(() => expect(get(selectedPlaceId)).toBe(2));
  expect(flyTo).toHaveBeenLastCalledWith(1, 1, 15);
  page.url = new URL('http://localhost/istota/location/?place=1');
  page.state = {};
  await waitFor(() => expect(get(selectedPlaceId)).toBe(1));
  expect(flyTo).toHaveBeenLastCalledWith(0, 0, 15);
  // A reload of the places list does not re-apply the link over a later pick.
  selectedPlaceId.set(null);
  locationPlaces.set([...get(locationPlaces)]);
  await Promise.resolve();
  expect(get(selectedPlaceId)).toBe(null);
  page.url = new URL('http://localhost/istota/location/?place=999');
  page.state = {};
  await waitFor(() => expect(get(selectedPlaceId)).toBe(null));
});

it('draws the places the sidebar lists, not every place', async () => {
  vi.useRealTimers();
  render(Page);
  await waitFor(() => expect(mapProps.current).not.toBeNull());
  const near = { radius_meters: 100, category: '', visit_count: 0, lat: 0, lon: 0 };
  locationPlaces.set([
    { ...near, id: 1, name: 'Near', distance_m: 300 },
    { ...near, id: 2, name: 'Far', distance_m: 900_000 },
  ]);
  placesAnchor.set({ lat: 0, lon: 0, timestamp: null, source: 'point' });
  const mapped = () => (mapProps.current?.places as { name: string }[]).map((p) => p.name);

  await waitFor(() => expect(mapped()).toEqual(['Near']));
  placesQuery.set('far');
  await waitFor(() => expect(mapped()).toEqual(['Far']));
  placesQuery.set('');
  locationPlacesNearby.set(false);
  await waitFor(() => expect(mapped()).toEqual(['Near', 'Far']));
});

it('hands a deep-linked place to the layout handler once', async () => {
  vi.useRealTimers();
  const select = vi.fn();
  onPlaceSelect.set(select);
  __history.reset('/istota/location/?place=2');
  render(Page);
  await waitFor(() => expect(getLocationCurrent).toHaveBeenCalledTimes(1));
  const beta = {
    id: 2,
    name: 'Beta',
    lat: 1,
    lon: 1,
    radius_meters: 100,
    category: '',
    visit_count: 0,
  };
  locationPlaces.set([beta]);
  await waitFor(() => expect(select).toHaveBeenCalledWith(beta));
  locationPlaces.set([{ ...beta }]);
  await Promise.resolve();
  expect(select).toHaveBeenCalledTimes(1);
});

it('hands a place clicked on the map to the layout, even one the filters hide', async () => {
  vi.useRealTimers();
  const select = vi.fn();
  const deselect = vi.fn();
  onPlaceSelect.set(select);
  onPlaceDeselect.set(deselect);
  render(Page);
  await waitFor(() => expect(mapProps.current).not.toBeNull());
  const base = { radius_meters: 100, category: '', visit_count: 0, lat: 0, lon: 0 };
  const far = { ...base, id: 2, name: 'Far', distance_m: 900_000 };
  locationPlaces.set([{ ...base, id: 1, name: 'Near', distance_m: 300 }, far]);
  placesAnchor.set({ lat: 0, lon: 0, timestamp: null, source: 'point' });
  await waitFor(() =>
    expect((mapProps.current?.places as { name: string }[]).map((p) => p.name)).toEqual(['Near']),
  );

  const onPlaceClick = mapProps.current?.onPlaceClick as (id: number) => void;
  onPlaceClick(2);
  expect(select).toHaveBeenCalledWith(far, { fromMap: true });
  onPlaceClick(999);
  expect(select).toHaveBeenCalledTimes(1);

  (mapProps.current?.onEmptyClick as () => void)();
  expect(deselect).toHaveBeenCalledTimes(1);
  // The page does not move the map itself; the layout's handler does.
  expect(flyTo).not.toHaveBeenCalled();
});
