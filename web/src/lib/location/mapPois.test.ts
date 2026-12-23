import { describe, expect, it } from 'vitest';
import locationMapSource from '$lib/components/location/LocationMap.svelte?raw';
import {
  POI_LABEL_LAYER,
  POI_MINZOOM,
  POI_SOURCE,
  poiFromFeature,
  poiLabelLayer,
  poiLayerIds,
} from './mapPois';

const vectorSource = { [POI_SOURCE]: { type: 'vector' as const, url: 'https://tiles.test/omt' } };

function style(layers: unknown[], sources: Record<string, unknown> = vectorSource) {
  return { sources, layers } as never;
}

describe('poiLayerIds', () => {
  it('adds its own label layer to a style that has the data and draws none of it', () => {
    const minimal = style([
      { id: 'water', type: 'fill', source: POI_SOURCE, 'source-layer': 'water' },
      { id: 'place_city', type: 'symbol', source: POI_SOURCE, 'source-layer': 'place' },
    ]);
    expect(poiLayerIds(minimal)).toEqual({ ids: [POI_LABEL_LAYER], addOwn: true });
  });

  it("uses a style's own POI layers and adds nothing beside them", () => {
    const busy = style([
      { id: 'poi_r1', type: 'symbol', source: POI_SOURCE, 'source-layer': 'poi' },
      { id: 'poi_r7', type: 'symbol', source: POI_SOURCE, 'source-layer': 'poi' },
    ]);
    expect(poiLayerIds(busy)).toEqual({ ids: ['poi_r1', 'poi_r7'], addOwn: false });
  });

  it('does not count the layer it added as the style drawing POIs', () => {
    const afterAdd = style([
      { id: POI_LABEL_LAYER, type: 'symbol', source: POI_SOURCE, 'source-layer': 'poi' },
    ]);
    expect(poiLayerIds(afterAdd)).toEqual({ ids: [POI_LABEL_LAYER], addOwn: true });
  });

  it('adds nothing to a raster basemap or a style without the source', () => {
    const raster = style([{ id: 'basemap-light', type: 'raster', source: 'light' }], {
      light: { type: 'raster', tiles: ['https://tiles.test/{z}/{x}/{y}.png'] },
    });
    expect(poiLayerIds(raster)).toEqual({ ids: [], addOwn: false });
    expect(poiLayerIds(undefined)).toEqual({ ids: [], addOwn: false });
  });
});

describe('poiLabelLayer', () => {
  it('reads named points from the poi layer at street zoom, in the colours given', () => {
    const layer = poiLabelLayer({ text: '#abcdef', halo: '#010101' });
    expect(layer).toMatchObject({
      id: POI_LABEL_LAYER,
      type: 'symbol',
      source: POI_SOURCE,
      'source-layer': 'poi',
      minzoom: POI_MINZOOM,
      paint: { 'text-color': '#abcdef', 'text-halo-color': '#010101' },
    });
    expect(layer.layout?.['text-font']).toEqual(['Noto Sans Regular']);
  });
});

describe('the labels LocationMap draws itself', () => {
  it('each name the font the glyph server has', () => {
    const layouts = locationMapSource.match(/layout: \{[^}]*'text-field'[^}]*\}/g) ?? [];
    expect(layouts).toHaveLength(2);
    for (const layout of layouts) expect(layout).toContain("'text-font': MAP_LABEL_FONT");
  });
});

function feature(properties: Record<string, unknown>, coordinates: unknown = [19.45, 51.77]) {
  return { properties, geometry: { type: 'Point', coordinates } };
}

describe('poiFromFeature', () => {
  it('takes the name, the position and a category the form offers', () => {
    expect(poiFromFeature(feature({ name: 'Lantern Cafe', class: 'cafe' }))).toEqual({
      name: 'Lantern Cafe',
      lat: 51.77,
      lon: 19.45,
      category: 'food',
    });
  });

  it('suggests no category for a class the form has no match for', () => {
    expect(poiFromFeature(feature({ name: 'Old Gate', class: 'monument' }))).toEqual({
      name: 'Old Gate',
      lat: 51.77,
      lon: 19.45,
    });
  });

  it('falls back to the Latin name and trims', () => {
    expect(poiFromFeature(feature({ name: '  ', 'name:latin': ' Kiosk ' }))?.name).toBe('Kiosk');
  });

  it('refuses a feature with no name, no point or no usable position', () => {
    expect(poiFromFeature(feature({ class: 'cafe' }))).toBeNull();
    expect(poiFromFeature(feature({ name: 'X' }, [Number.NaN, 1]))).toBeNull();
    expect(poiFromFeature(feature({ name: 'X' }, [1]))).toBeNull();
    expect(
      poiFromFeature({ properties: { name: 'X' }, geometry: { type: 'Polygon', coordinates: [] } }),
    ).toBeNull();
  });

  it('brings a longitude from a neighbouring world copy back into range', () => {
    expect(poiFromFeature(feature({ name: 'Far East' }, [-190, 10]))?.lon).toBe(170);
    expect(poiFromFeature(feature({ name: 'Far West' }, [370, 10]))?.lon).toBe(10);
  });
});
