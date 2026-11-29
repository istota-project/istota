/**
 * The map's place hit test, as pure choices: which of the features under a
 * click is the place it meant, and whether a click may select at all. The
 * MapLibre wiring around them needs WebGL, so it is checked in a browser.
 */
import { describe, expect, it } from 'vitest';

import {
  PLACE_HIT_PX,
  hitBox,
  nearestPlaceHit,
  shouldSelectPlace,
  type PlaceHitFeature,
} from './placeHit';

function feature(id: number, lon: number, lat: number): PlaceHitFeature {
  return { id, properties: { id }, geometry: { type: 'Point', coordinates: [lon, lat] } };
}

// One degree is one pixel, so a feature's screen position is its coordinates.
const project = ([lon, lat]: [number, number]) => ({ x: lon, y: lat });

describe('nearestPlaceHit', () => {
  it('picks the feature whose centre is nearest the click', () => {
    const features = [feature(1, 8, 0), feature(2, 3, 4), feature(3, -9, 0)];
    expect(nearestPlaceHit(features, { x: 2, y: 3 }, project)).toBe(2);
  });

  it('is null when nothing is under the click', () => {
    expect(nearestPlaceHit([], { x: 0, y: 0 }, project)).toBeNull();
  });

  it('keeps the first of two features at the same distance', () => {
    const features = [feature(7, 5, 0), feature(8, -5, 0)];
    expect(nearestPlaceHit(features, { x: 0, y: 0 }, project)).toBe(7);
  });

  it('reads the place id from the properties when the feature has none of its own', () => {
    const bare: PlaceHitFeature = {
      properties: { id: 42 },
      geometry: { type: 'Point', coordinates: [1, 1] },
    };
    expect(nearestPlaceHit([bare], { x: 0, y: 0 }, project)).toBe(42);
  });

  it('skips a feature that names no place or is not a point', () => {
    const features: PlaceHitFeature[] = [
      { properties: {}, geometry: { type: 'Point', coordinates: [0, 0] } },
      {
        properties: { id: 5 },
        geometry: {
          type: 'LineString',
          coordinates: [
            [0, 0],
            [1, 1],
          ],
        },
      },
      feature(6, 9, 9),
    ];
    expect(nearestPlaceHit(features, { x: 0, y: 0 }, project)).toBe(6);
  });
});

describe('hitBox', () => {
  it('spans the hit radius each side of the click', () => {
    expect(PLACE_HIT_PX).toBe(10);
    expect(hitBox({ x: 100, y: 50 })).toEqual([
      [90, 40],
      [110, 60],
    ]);
  });
});

describe('shouldSelectPlace', () => {
  it('selects on a plain click', () => {
    expect(shouldSelectPlace({ picking: false, hitCluster: false })).toBe(true);
  });

  it('leaves the click to "+ New place" while picking', () => {
    expect(shouldSelectPlace({ picking: true, hitCluster: false })).toBe(false);
  });

  it('leaves the click to a cluster or dismissed zone that already took it', () => {
    expect(shouldSelectPlace({ picking: false, hitCluster: true })).toBe(false);
  });
});
