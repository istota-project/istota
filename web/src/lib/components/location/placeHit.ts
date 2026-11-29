/**
 * The choices behind selecting a place on the location map, kept out of
 * `LocationMap.svelte` so they can be tested without WebGL. The map queries a
 * box around the click on the place layers and hands the features here.
 */

/** How far from a place's dot a click still selects it, in pixels. */
export const PLACE_HIT_PX = 10;

/** The layers that draw a place: its dot, its label and its radius. */
export const PLACE_HIT_LAYERS = ['place-dots', 'place-labels', 'place-radius'];

/** Layers whose own click handlers take a click before a place can. */
export const OWN_CLICK_LAYERS = [
  'cluster-markers',
  'cluster-labels',
  'dismissed-center',
  'dismissed-zones',
];

/** Of those, the ones that set the pointer cursor themselves on hover. */
export const OWN_HOVER_LAYERS = ['cluster-markers', 'cluster-labels', 'dismissed-center'];

export interface ScreenPoint {
  x: number;
  y: number;
}

/** The part of a rendered GeoJSON feature the hit test reads. */
export interface PlaceHitFeature {
  id?: string | number;
  properties?: Record<string, unknown> | null;
  geometry: { type: string; coordinates?: unknown };
}

function placeIdOf(feature: PlaceHitFeature): number | null {
  const id = feature.properties?.id ?? feature.id;
  return typeof id === 'number' && Number.isFinite(id) ? id : null;
}

/** The query box for a click: `PLACE_HIT_PX` each side of the point. */
export function hitBox(
  point: ScreenPoint,
  px: number = PLACE_HIT_PX,
): [[number, number], [number, number]] {
  return [
    [point.x - px, point.y - px],
    [point.x + px, point.y + px],
  ];
}

/**
 * The place whose centre is nearest the click, in screen pixels, or null when
 * no feature names one. `project` turns a `[lon, lat]` into a screen point. A
 * tie keeps the first feature.
 */
export function nearestPlaceHit(
  features: PlaceHitFeature[],
  point: ScreenPoint,
  project: (lonLat: [number, number]) => ScreenPoint,
): number | null {
  let best: number | null = null;
  let bestDistance = Infinity;
  for (const feature of features) {
    const id = placeIdOf(feature);
    if (id === null || feature.geometry.type !== 'Point') continue;
    const [lon, lat] = feature.geometry.coordinates as [number, number];
    const at = project([lon, lat]);
    const distance = Math.hypot(at.x - point.x, at.y - point.y);
    if (distance < bestDistance) {
      best = id;
      bestDistance = distance;
    }
  }
  return best;
}

/**
 * Whether a map click may select a place. Picking a spot for "+ New place"
 * wins, and so does a cluster or dismissed zone whose own handler already ran.
 */
export function shouldSelectPlace(state: { picking: boolean; hitCluster: boolean }): boolean {
  return !state.picking && !state.hitCluster;
}
