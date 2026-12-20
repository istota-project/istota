import { derived, writable, type Readable } from 'svelte/store';
import { getLocationPlaces, type DiscoveredCluster, type Place, type PlacesAnchor } from '$lib/api';
import { LOCAL_RADIUS_KM } from '$lib/location-constants';
import type { MapPoi } from '$lib/location/mapPois';
import { parsePlaceQuery, searchPlaces } from '$lib/location-search';
import { persistedWritable } from './persistedWritable';

/**
 * Every saved place, loaded once by the location layout. The history page and
 * the `?place=` deep link read the whole list; what the sidebar and map show
 * is `visiblePlaces`.
 */
export const locationPlaces = writable<Place[]>([]);

/** The newest tracker fix the places' `distance_m` was measured from; null with none. */
export const placesAnchor = writable<PlacesAnchor | null>(null);

function asBoolean(fallback: boolean): (value: unknown) => boolean {
  return (value) => (typeof value === 'boolean' ? value : fallback);
}

/** Sidebar toggle: only places within `LOCAL_RADIUS_KM` of the anchor. */
export const locationPlacesNearby = persistedWritable(
  'locationPlacesNearby',
  true,
  asBoolean(true),
);

/** Sidebar toggle: only places with no recorded visit. */
export const locationPlacesUnvisited = persistedWritable(
  'locationPlacesUnvisited',
  false,
  asBoolean(false),
);

/**
 * The sidebar's search text. Not persisted: it outlives a move between
 * `/location` and `/location/history`, but a query left over from before a
 * reload would hide places with nothing to say why.
 */
export const placesQuery = writable<string>('');

/** Callback to fly the active map to a position. Set by each page's map. */
export const mapFlyTo = writable<((lat: number, lon: number, zoom?: number) => void) | undefined>(
  undefined,
);

/** Currently selected place ID (for drag-to-reposition on the map). */
export const selectedPlaceId = writable<number | null>(null);

/** Callback when a place is dragged on the map. Set by layout. */
export const onPlaceMove = writable<
  ((placeId: number, lat: number, lon: number) => void) | undefined
>(undefined);

/**
 * Layout-provided handler for a place clicked on the map: the same toggle as
 * clicking its sidebar row, plus bringing that row into view.
 */
export const onPlaceSelect = writable<
  ((place: Place, opts?: { fromMap?: boolean }) => void) | undefined
>(undefined);

/** Layout-provided handler for a click on empty map: closes the selected place. */
export const onPlaceDeselect = writable<(() => void) | undefined>(undefined);

/** True when the user is in "+ New place" picking mode. Set by layout, read by route maps. */
export const pickingPlace = writable<boolean>(false);

/**
 * Layout-provided handler invoked when the active map is clicked while
 * `pickingPlace` is true, when a discovered cluster is clicked, or when a
 * named place in the basemap is clicked (`poi`, which prefills the form).
 */
export const requestNewPlace = writable<
  | ((args: { lat: number; lon: number; cluster?: DiscoveredCluster; poi?: MapPoi }) => void)
  | undefined
>(undefined);

/**
 * Bumped whenever a place or cluster mutation completes (create/dismiss). Pages
 * subscribed to clusters/dismissed lists watch this to know when to reload.
 */
export const discoverDirty = writable<number>(0);

export function bumpDiscoverDirty(): void {
  discoverDirty.update((n) => n + 1);
}

/** Whether a place is inside the Nearby radius. False with no `distance_m`, i.e. no anchor. */
export function isNearby(place: Place): boolean {
  return place.distance_m !== undefined && place.distance_m <= LOCAL_RADIUS_KM * 1000;
}

/**
 * The sidebar's search, over every place whatever the toggles say. `active`
 * is false when the query parses to no terms, and `results` is then empty.
 * The selected place is not added here, so a retained non-match is never
 * listed as a match.
 */
export const placeSearchResults: Readable<{ active: boolean; results: Place[] }> = derived(
  [locationPlaces, placesQuery],
  ([$places, $query]) => {
    if (parsePlaceQuery($query).length === 0) return { active: false, results: [] };
    return { active: true, results: searchPlaces($places, $query) };
  },
);

/**
 * What the sidebar and the map show. A search replaces the toggles; without
 * one, Nearby (when there is an anchor) and Not visited narrow the list. The
 * selected place is kept in both cases, so a deep link or a far place picked
 * on the map still has its marker and stats panel.
 */
export const visiblePlaces: Readable<Place[]> = derived(
  [
    locationPlaces,
    placeSearchResults,
    placesAnchor,
    locationPlacesNearby,
    locationPlacesUnvisited,
    selectedPlaceId,
  ],
  ([$places, $search, $anchor, $nearby, $unvisited, $selectedId]) => {
    if ($search.active) {
      const results = $search.results;
      if ($selectedId === null || results.some((p) => p.id === $selectedId)) return results;
      const selected = $places.find((p) => p.id === $selectedId);
      return selected ? [...results, selected] : results;
    }
    const nearbyApplies = $nearby && $anchor !== null;
    return $places.filter((p) => {
      if (p.id === $selectedId) return true;
      if (nearbyApplies && !isNearby(p)) return false;
      if ($unvisited && p.visit_count !== 0) return false;
      return true;
    });
  },
);

/**
 * Reload places, measured from the last fix, and the anchor with them. On a
 * failure both keep their previous values, so a transient error does not
 * empty the list or switch Nearby off.
 */
export async function reloadPlaces(): Promise<void> {
  const resp = await getLocationPlaces({ near: 'last' });
  locationPlaces.set(resp.places);
  placesAnchor.set(resp.anchor ?? null);
}
