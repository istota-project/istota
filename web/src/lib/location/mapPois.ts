/**
 * Named places from the basemap's own tiles, drawn as labels and turned into a
 * new saved place on a click.
 *
 * OpenFreeMap's `positron` and `dark` styles read the OpenMapTiles vector
 * source, which carries a `poi` layer with every named place, but draw none of
 * it. So the data is already in the tiles the map downloads; this adds one
 * symbol layer for it rather than switching to a busier style. A style that
 * draws its own POI layers (OpenFreeMap's `liberty`, say, set as a custom
 * basemap) keeps them, and clicks use those. A raster basemap has no source to
 * read, and nothing is added.
 */

import type maplibregl from 'maplibre-gl';

export const POI_SOURCE = 'openmaptiles';
export const POI_SOURCE_LAYER = 'poi';
export const POI_LABEL_LAYER = 'osm-poi-labels';
/** From street level only: below it a city centre is a wall of names. */
export const POI_MINZOOM = 16;

/**
 * The only face both OpenFreeMap styles load from their glyph server. A symbol
 * layer that names none asks for MapLibre's default, which the server lacks.
 */
export const MAP_LABEL_FONT = ['Noto Sans Regular'];

export interface MapPoi {
  name: string;
  lat: number;
  lon: number;
  /** A category the place form offers, when the POI's class maps onto one. */
  category?: string;
}

type StyleLike = Pick<maplibregl.StyleSpecification, 'sources' | 'layers'>;

/**
 * The layers a click should read POIs from: the style's own POI layers when it
 * draws them, else the one this module adds, else none.
 */
export function poiLayerIds(style: StyleLike | undefined): {
  ids: string[];
  addOwn: boolean;
} {
  if (!style) return { ids: [], addOwn: false };
  const own = style.layers
    .filter(
      (l) =>
        l.id !== POI_LABEL_LAYER &&
        'source' in l &&
        l.source === POI_SOURCE &&
        'source-layer' in l &&
        l['source-layer'] === POI_SOURCE_LAYER,
    )
    .map((l) => l.id);
  if (own.length > 0) return { ids: own, addOwn: false };
  const source = style.sources[POI_SOURCE];
  if (!source || source.type !== 'vector') return { ids: [], addOwn: false };
  return { ids: [POI_LABEL_LAYER], addOwn: true };
}

export function poiLabelLayer(colors: {
  text: string;
  halo: string;
}): maplibregl.SymbolLayerSpecification {
  return {
    id: POI_LABEL_LAYER,
    type: 'symbol',
    source: POI_SOURCE,
    'source-layer': POI_SOURCE_LAYER,
    minzoom: POI_MINZOOM,
    filter: ['all', ['==', ['geometry-type'], 'Point'], ['has', 'name']],
    layout: {
      'text-field': ['coalesce', ['get', 'name'], ['get', 'name:latin']],
      'text-font': MAP_LABEL_FONT,
      'text-size': 11,
      'text-max-width': 8,
      'text-padding': 4,
      // OpenMapTiles ranks a POI by importance, lower first.
      'symbol-sort-key': ['get', 'rank'],
    },
    paint: {
      'text-color': colors.text,
      'text-halo-color': colors.halo,
      'text-halo-width': 1.25,
    },
  };
}

// OpenMapTiles `class` values onto the place form's own categories. A class
// not listed suggests nothing and the form keeps its default.
const CATEGORY_BY_CLASS: Record<string, string> = {
  bakery: 'food',
  bar: 'food',
  beer: 'food',
  cafe: 'food',
  fast_food: 'food',
  ice_cream: 'food',
  restaurant: 'food',
  alcohol_shop: 'shopping',
  clothing_store: 'shopping',
  grocery: 'shopping',
  shop: 'shopping',
  hospital: 'medical',
  doctors: 'medical',
  dentist: 'medical',
  pharmacy: 'medical',
  lodging: 'hotel',
  bus: 'transit',
  railway: 'transit',
  ferry_terminal: 'transit',
  aerialway: 'transit',
  fitness: 'gym',
  sports: 'gym',
};

/** The place a clicked POI feature names, or null when it names none. */
export function poiFromFeature(feature: {
  properties?: Record<string, unknown> | null;
  geometry: { type: string; coordinates?: unknown };
}): MapPoi | null {
  if (feature.geometry.type !== 'Point') return null;
  const coords = feature.geometry.coordinates;
  if (!Array.isArray(coords) || coords.length < 2) return null;
  const [lon, lat] = coords;
  if (typeof lon !== 'number' || typeof lat !== 'number') return null;
  if (!Number.isFinite(lon) || !Number.isFinite(lat)) return null;

  const props = feature.properties ?? {};
  const raw = [props.name, props['name:latin']].find(
    (v): v is string => typeof v === 'string' && v.trim() !== '',
  );
  if (!raw) return null;

  const cls = typeof props.class === 'string' ? props.class : '';
  const category = CATEGORY_BY_CLASS[cls];
  // A world copy east or west of the first reports its longitude unwrapped.
  const wrapped = lon >= -180 && lon <= 180 ? lon : ((((lon + 180) % 360) + 360) % 360) - 180;
  return { name: raw.trim(), lat, lon: wrapped, ...(category ? { category } : {}) };
}
