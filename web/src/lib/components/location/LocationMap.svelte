<!--
  design-lint-allow-file: data-viz + third-party chrome.

  Two reasons, neither fixable by reaching for a token:

  1. MapLibre paint properties are read by a WebGL renderer, not the CSS engine,
     so they cannot resolve `var(--token)` — a paint spec has to carry a literal.
     The JS-side mirror of the palette lives in `$lib/location-constants`.
  2. The `.maplibregl-*` rules restyle vendor DOM this component does not own, so
     they are `!important` overrides of another stylesheet rather than our own
     design language.

  Theme switching is handled imperatively in `applyThemeColors()` instead of by a
  token pair, for reason 1.
-->
<script lang="ts">
  import { onMount, onDestroy } from 'svelte';
  import { get } from 'svelte/store';
  import maplibregl from 'maplibre-gl';
  import 'maplibre-gl/dist/maplibre-gl.css';
  import type { LocationPing, Place, DiscoveredCluster, DismissedCluster } from '$lib/api';
  import { basemapOnce } from '$lib/api';
  import { ACTIVITY_COLORS, speedGradientStops } from '$lib/location-constants';
  import { buildEdges, filterAccuratePings, greatCircleArc } from '$lib/location-path';
  import {
    BASEMAP_DARK_LAYER,
    BASEMAP_LIGHT_LAYER,
    DEFAULT_BASEMAP,
    buildRasterStyle,
    isRaster,
    mapRequest,
    styleUrlFor,
    type BasemapSpec,
  } from '$lib/basemap';
  import { AttributionTextControl } from '$lib/location/attributionControl';
  import { theme } from '$lib/stores/theme';
  import {
    OWN_CLICK_LAYERS,
    OWN_HOVER_LAYERS,
    PLACE_HIT_LAYERS,
    hitBox,
    nearestPlaceHit,
    shouldSelectPlace,
  } from './placeHit';
  import {
    MAP_LABEL_FONT,
    POI_LABEL_LAYER,
    poiFromFeature,
    poiLabelLayer,
    poiLayerIds,
    type MapPoi,
  } from '$lib/location/mapPois';

  interface Props {
    center?: [number, number];
    zoom?: number;
    pings?: LocationPing[];
    places?: Place[];
    clusters?: DiscoveredCluster[];
    dismissedClusters?: DismissedCluster[];
    currentPosition?: { lat: number; lon: number } | null;
    currentSource?: 'tracker' | 'browser';
    showPath?: boolean;
    showHeat?: boolean;
    activeActivityTypes?: Set<string> | null;
    selectedPlaceId?: number | null;
    pickingLocation?: boolean;
    onClusterClick?: (cluster: DiscoveredCluster) => void;
    onDismissedClusterClick?: (dismissed: DismissedCluster) => void;
    onPlaceMove?: (placeId: number, lat: number, lon: number) => void;
    onMapClick?: (lat: number, lon: number) => void;
    onPlaceClick?: (placeId: number) => void;
    onEmptyClick?: () => void;
    onPoiClick?: (poi: MapPoi) => void;
  }

  let {
    // Neutral world view as the pre-data default. fitBounds() snaps to the
    // actual pings the moment they load, so this only shows during the
    // sub-second init — a zoomed-out globe reads as "loading" rather than a
    // specific wrong city (this used to default to LA, which looked like the
    // map had geolocated the user).
    center = [0, 20],
    zoom = 1.5,
    pings = [],
    places = [],
    clusters = [],
    dismissedClusters = [],
    currentPosition = null,
    currentSource = 'tracker',
    showPath = true,
    showHeat = false,
    activeActivityTypes = null,
    selectedPlaceId = null,
    pickingLocation = false,
    onClusterClick,
    onDismissedClusterClick,
    onPlaceMove,
    onMapClick,
    onPlaceClick,
    onEmptyClick,
    onPoiClick,
  }: Props = $props();

  let container: HTMLDivElement;
  // Where the background tiles come from. Starts on the keyless default so a
  // failed or slow config fetch still renders a map rather than a blank box.
  let basemap: BasemapSpec = DEFAULT_BASEMAP;
  // The style URL currently loaded, for vector providers only. Guards against
  // a redundant setStyle, which would drop and re-add every data layer.
  let currentStyleUrl = '';
  // Layer-scoped listeners live on the Map, not the Style, so they survive
  // setStyle. Re-running addLayers must not bind them a second time.
  let layerHandlersBound = false;
  // Recovery timer for a vector style swap that never completes. See
  // applyBasemapTheme.
  let styleFallbackTimer: ReturnType<typeof setTimeout> | undefined;

  // How long a vector style gets to load before the swap is treated as failed.
  // Generous: this is a recovery path, and cutting a slow-but-working style
  // short would swap a rendering basemap out from under the user.
  const STYLE_LOAD_TIMEOUT_MS = 15000;

  let map: maplibregl.Map | undefined;
  // `$state`, not a plain `let`. The map is now built after a config fetch
  // rather than synchronously in onMount, so the `$effect` blocks below run
  // once before `map` exists. A non-reactive flag means none of them re-runs
  // when it does — the theme, the drag marker and the picking cursor were all
  // silently dropped on that path, and a theme toggle during a vector style
  // swap was dropped the same way.
  let mapLoaded = $state(false);
  let hasFittedBounds = false;
  let currentMarker: maplibregl.Marker | undefined;
  let dragMarker: maplibregl.Marker | undefined;
  let resizeObserver: ResizeObserver | undefined;
  let pickClickHandler: ((e: maplibregl.MapMouseEvent) => void) | null = null;
  // The newest mousemove waiting for the next animation frame's hover test.
  let hoverEvent: maplibregl.MapMouseEvent | null = null;
  let hoverFrame = 0;
  // A place's name under the pointer, for zooms where its label is not drawn.
  let hoverPopup: maplibregl.Popup | undefined;
  let hoverPopupPlace: number | null = null;
  // The `place-labels` layer's minzoom.
  const PLACE_LABEL_MINZOOM = 12;
  // The basemap's own named places a click can open the new-place form on;
  // set per style in addLayers.
  let poiLayers: string[] = [];

  export function flyTo(lat: number, lon: number, z?: number) {
    map?.flyTo({ center: [lon, lat], zoom: z ?? 15, duration: 800 });
  }

  function buildPathGeoJSON(pings: LocationPing[]): GeoJSON.FeatureCollection {
    const edges = buildEdges(pings, activeActivityTypes);
    if (edges.length === 0) return { type: 'FeatureCollection', features: [] };

    const features: GeoJSON.Feature[] = edges.map((e) => {
      if (e.gap === 'flight') {
        return {
          type: 'Feature',
          properties: { segment_type: 'flight-gap' },
          geometry: {
            type: 'LineString',
            coordinates: greatCircleArc(e.a[0], e.a[1], e.b[0], e.b[1]),
          },
        };
      }
      if (e.gap === 'sparse') {
        return {
          type: 'Feature',
          properties: { segment_type: 'sparse-gap' },
          geometry: { type: 'LineString', coordinates: [e.a, e.b] },
        };
      }
      return {
        type: 'Feature',
        properties: {
          segment_type: 'activity',
          speed_kmh: e.speedKmh,
        },
        geometry: { type: 'LineString', coordinates: [e.a, e.b] },
      };
    });

    return { type: 'FeatureCollection', features };
  }

  // Cap per-ping dwell weight so a data-collection gap (phone off, lost signal)
  // doesn't dominate the heatmap. 300 s matches the default visit-exit threshold.
  const HEATMAP_MAX_DWELL_S = 300;

  function buildPingPointsGeoJSON(pings: LocationPing[]): GeoJSON.FeatureCollection {
    const sorted = [...pings].sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp));
    const ts = sorted.map((p) => Date.parse(p.timestamp));
    const dwellS = sorted.map((_, i) => {
      const next = i + 1 < ts.length ? (ts[i + 1] - ts[i]) / 1000 : NaN;
      const prev = i > 0 ? (ts[i] - ts[i - 1]) / 1000 : NaN;
      const gap = Number.isFinite(next) ? next : prev;
      if (!Number.isFinite(gap) || gap <= 0) return 0;
      return Math.min(gap, HEATMAP_MAX_DWELL_S);
    });
    return {
      type: 'FeatureCollection',
      features: sorted.map((p, i) => ({
        type: 'Feature' as const,
        properties: {
          timestamp: p.timestamp,
          place: p.place,
          activity_type: p.activity_type ?? 'stationary',
          dwell_s: dwellS[i],
        },
        geometry: { type: 'Point' as const, coordinates: [p.lon, p.lat] },
      })),
    };
  }

  function buildClustersGeoJSON(clusters: DiscoveredCluster[]): GeoJSON.FeatureCollection {
    return {
      type: 'FeatureCollection',
      features: clusters.map((c) => ({
        type: 'Feature' as const,
        properties: {
          total_pings: c.total_pings,
          first_seen: c.first_seen,
          last_seen: c.last_seen,
          radius_meters: c.radius_meters ?? 100,
        },
        geometry: { type: 'Point' as const, coordinates: [c.lon, c.lat] },
      })),
    };
  }

  function buildDismissedGeoJSON(rows: DismissedCluster[]): GeoJSON.FeatureCollection {
    return {
      type: 'FeatureCollection',
      features: rows.map((d) => ({
        type: 'Feature' as const,
        properties: {
          id: d.id,
          radius_meters: d.radius_meters,
          dismissed_at: d.dismissed_at,
        },
        geometry: { type: 'Point' as const, coordinates: [d.lon, d.lat] },
      })),
    };
  }

  function buildPlacesGeoJSON(places: Place[]): GeoJSON.FeatureCollection {
    return {
      type: 'FeatureCollection',
      features: places.map((p) => ({
        type: 'Feature' as const,
        id: p.id,
        properties: {
          id: p.id,
          name: p.name,
          category: p.category,
          radius_meters: p.radius_meters,
        },
        geometry: { type: 'Point' as const, coordinates: [p.lon, p.lat] },
      })),
    };
  }

  // Speed gradient: interpolate color along a continuous km/h scale. The stop
  // colors are theme-dependent (the light basemap needs a darker green→orange
  // band), so this is rebuilt on every theme switch.
  function speedColorExpr(t: 'light' | 'dark'): any {
    return [
      'interpolate',
      ['linear'],
      ['get', 'speed_kmh'],
      ...speedGradientStops(t).flatMap(([kmh, color]) => [kmh, color]),
    ];
  }

  // Place dots read their colours from app tokens, since a paint property
  // cannot hold a var(). The fallbacks are the dark theme's values, for a
  // stylesheet that has not loaded.
  function tokenColor(name: string, fallback: string): string {
    const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return value || fallback;
  }

  function haloColor(t: 'light' | 'dark'): string {
    return t === 'light' ? '#ffffff' : '#111111';
  }

  function poiColors(t: 'light' | 'dark') {
    const fallback = t === 'light' ? '#5f6670' : '#8a939b';
    return { text: tokenColor('--map-poi-label', fallback), halo: haloColor(t) };
  }

  function isSelectedPlace(): any {
    return ['==', ['get', 'id'], selectedPlaceId ?? -1];
  }

  // 3 px at z4 to 5 px from z14; the selected place 7 px at every zoom. The
  // zoom interpolation has to be the outermost expression, so the selection
  // case sits inside each stop.
  function placeDotRadius(): any {
    const selected = isSelectedPlace();
    return [
      'interpolate',
      ['linear'],
      ['zoom'],
      4,
      ['case', selected, 7, 3],
      14,
      ['case', selected, 7, 5],
    ];
  }

  function placeDotColor(): any {
    return [
      'case',
      isSelectedPlace(),
      tokenColor('--map-place-dot-selected', '#ffc107'),
      tokenColor('--map-place-dot', '#6cb6ff'),
    ];
  }

  function updatePlaceDots(t: 'light' | 'dark') {
    if (!map || !mapLoaded || !map.getLayer('place-dots')) return;
    map.setPaintProperty('place-dots', 'circle-radius', placeDotRadius());
    map.setPaintProperty('place-dots', 'circle-color', placeDotColor());
    map.setPaintProperty('place-dots', 'circle-stroke-color', haloColor(t));
    map.setLayoutProperty('place-dots', 'circle-sort-key', ['case', isSelectedPlace(), 1, 0]);
  }

  function presentLayers(ids: string[]): string[] {
    const m = map;
    return m ? ids.filter((id) => m.getLayer(id) !== undefined) : [];
  }

  function hitsLayers(point: maplibregl.Point, ids: string[]): boolean {
    const layers = presentLayers(ids);
    if (!map || layers.length === 0) return false;
    return map.queryRenderedFeatures(point, { layers }).length > 0;
  }

  // The place a click or hover at `point` means: any place layer within
  // PLACE_HIT_PX of it, nearest centre first. Longitudes are moved onto the
  // world copy under the pointer before projecting, so a place across the
  // antimeridian is measured on the side it is drawn.
  function placeAt(point: maplibregl.Point, pointerLng: number): number | null {
    if (!map || !mapLoaded) return null;
    const layers = presentLayers(PLACE_HIT_LAYERS);
    if (layers.length === 0) return null;
    const m = map;
    const features = m.queryRenderedFeatures(hitBox(point), { layers });
    return nearestPlaceHit(features, point, ([lon, lat]) =>
      m.project([lon + 360 * Math.round((pointerLng - lon) / 360), lat]),
    );
  }

  // The basemap POI under `point`, topmost label first.
  function poiAt(point: maplibregl.Point): MapPoi | null {
    const layers = presentLayers(poiLayers);
    if (!map || !mapLoaded || layers.length === 0) return null;
    for (const feature of map.queryRenderedFeatures(hitBox(point), { layers })) {
      const poi = poiFromFeature(feature);
      if (poi) return poi;
    }
    return null;
  }

  // MapLibre fires no click after a drag, so a pan never lands here. A saved
  // place outranks a basemap POI under the same click.
  function handlePlaceMapClick(e: maplibregl.MapMouseEvent) {
    const picking = pickingLocation;
    const hitCluster = !picking && hitsLayers(e.point, OWN_CLICK_LAYERS);
    if (!shouldSelectPlace({ picking, hitCluster })) return;
    const placeId = placeAt(e.point, e.lngLat.lng);
    if (placeId !== null) {
      onPlaceClick?.(placeId);
      return;
    }
    const poi = onPoiClick ? poiAt(e.point) : null;
    if (poi) onPoiClick?.(poi);
    else if (selectedPlaceId !== null) onEmptyClick?.();
  }

  function setCursor(cursor: string) {
    if (!map) return;
    const canvas = map.getCanvas();
    if (canvas.style.cursor !== cursor) canvas.style.cursor = cursor;
  }

  function runHoverTest() {
    hoverFrame = 0;
    const e = hoverEvent;
    hoverEvent = null;
    if (!e || !map || pickingLocation || (!onPlaceClick && !onPoiClick)) return;
    // A button held down is a pan in progress; MapLibre draws its own cursor.
    if (e.originalEvent.buttons !== 0) return;
    // The cluster layers set and clear the pointer themselves.
    if (hitsLayers(e.point, OWN_HOVER_LAYERS)) return;
    // A saved place under the pointer blocks the POI beneath it, as on click.
    const placeId = placeAt(e.point, e.lngLat.lng);
    const overPlace = placeId !== null && onPlaceClick !== undefined;
    const overPoi = placeId === null && onPoiClick !== undefined && poiAt(e.point) !== null;
    setCursor(overPlace || overPoi ? 'pointer' : '');
    showHoverName(onPlaceClick && map.getZoom() < PLACE_LABEL_MINZOOM ? placeId : null);
  }

  function showHoverName(placeId: number | null) {
    if (placeId === hoverPopupPlace) return;
    hoverPopupPlace = placeId;
    const place = placeId === null ? undefined : places.find((p) => p.id === placeId);
    if (!map || !place) {
      hoverPopup?.remove();
      return;
    }
    hoverPopup ??= new maplibregl.Popup({
      closeButton: false,
      closeOnClick: false,
      offset: 10,
      className: 'place-hover-popup',
    });
    hoverPopup.setLngLat([place.lon, place.lat]).setText(place.name).addTo(map);
  }

  function handlePlaceHover(e: maplibregl.MapMouseEvent) {
    hoverEvent = e;
    if (hoverFrame === 0) hoverFrame = requestAnimationFrame(runHoverTest);
  }

  function handlePlaceHoverEnd() {
    if (hoverFrame !== 0) cancelAnimationFrame(hoverFrame);
    hoverFrame = 0;
    hoverEvent = null;
    showHoverName(null);
    if (!pickingLocation) setCursor('');
  }

  function metersToPixels(lat: number, meters: number, zoom: number): number {
    return meters / ((78271.484 * Math.cos((lat * Math.PI) / 180)) / Math.pow(2, zoom));
  }

  function initMap() {
    // The basemap comes from deployment config (ISSUE-334). A raster provider
    // gets both themes in one style so a light/dark switch stays an instant
    // visibility toggle; a vector provider is a style URL per theme, and
    // switching means setStyle, which is why applyBasemapTheme re-adds the
    // data layers afterwards.
    const startTheme = get(theme) === 'light' ? 'light' : 'dark';
    currentStyleUrl = isRaster(basemap) ? '' : styleUrlFor(basemap, startTheme);
    map = new maplibregl.Map({
      container,
      style: isRaster(basemap) ? buildRasterStyle(basemap, startTheme) : currentStyleUrl,
      center: center as [number, number],
      zoom,
      attributionControl: false,
      transformRequest: mapRequest,
    });

    map.addControl(new maplibregl.NavigationControl({ showCompass: false }), 'top-right');
    map.addControl(new AttributionTextControl(basemap.attribution), 'bottom-right');

    map.on('load', () => {
      mapLoaded = true;
      addSources();
      addLayers();
      updateSources();
      updateCurrentMarker();
      updateDragMarker();
      applyMapTheme(get(theme));
      fitBounds();
    });
  }

  // Idempotent, because this now runs twice: once on the map's own `load`, and
  // again after a vector theme swap replaces the style. MapLibre's
  // `addSource` *throws* on a duplicate id (unlike `addLayer`, which only
  // fires an error event), and a throw here escapes into MapLibre's event
  // dispatch and skips everything after it — leaving the flag saying the map
  // is healthy and no data layers on it.
  function addSource(id: string, data: GeoJSON.FeatureCollection) {
    if (!map || map.getSource(id)) return;
    map.addSource(id, { type: 'geojson', data });
  }

  function addSources() {
    if (!map) return;
    addSource('path', buildPathGeoJSON([]));
    addSource('ping-points', buildPingPointsGeoJSON([]));
    addSource('places', buildPlacesGeoJSON([]));
    addSource('clusters', buildClustersGeoJSON([]));
    addSource('dismissed', buildDismissedGeoJSON([]));
  }

  function addLayers() {
    if (!map) return;
    // Same reason as addSources: a re-run must not double-add. Bailing on the
    // first layer is right because they are added as one batch.
    if (map.getLayer('place-radius')) return;

    // Basemap POI names, first so every layer of the user's own draws above
    // them and a saved place's label wins a collision.
    const pois = poiLayerIds(map.getStyle());
    poiLayers = pois.ids;
    if (pois.addOwn) {
      map.addLayer(poiLabelLayer(poiColors(get(theme) === 'light' ? 'light' : 'dark')));
    }

    // Place radius circles — meters to pixels via exponential zoom interpolation.
    // At zoom z, ground resolution at lat ~34°: meters/px = 78271.484 * cos(34°) / 2^z
    // Divisor = meters/px, so circle-radius = radius_meters / divisor = pixels.
    // MapLibre clamps (doesn't extrapolate) past the last stop, so stops must
    // span the full usable zoom range.
    const mPerPxBase = 78271.484 * Math.cos((34.1 * Math.PI) / 180); // ~64810
    map.addLayer({
      id: 'place-radius',
      type: 'circle',
      source: 'places',
      paint: {
        'circle-radius': [
          'interpolate',
          ['exponential', 2],
          ['zoom'],
          8,
          ['/', ['get', 'radius_meters'], mPerPxBase / 256], // z8
          16,
          ['/', ['get', 'radius_meters'], mPerPxBase / 65536], // z16
          22,
          ['/', ['get', 'radius_meters'], mPerPxBase / 4194304], // z22
        ],
        'circle-color': 'rgba(51, 51, 51, 0.15)',
        'circle-stroke-color': '#555',
        'circle-stroke-width': 1,
      },
    });

    // Sparse-sampling connectors — Overland's significant-location-change
    // mode (and any time the phone misses pings for a few minutes) produces
    // big spatial gaps that are still ground travel. Quiet neutral dash so
    // they read as "we didn't see this leg" rather than "this leg was a
    // teleport." Straight 2-point line — no arc, since it's local.
    map.addLayer({
      id: 'path-gap-sparse',
      type: 'line',
      source: 'path',
      filter: ['==', ['get', 'segment_type'], 'sparse-gap'],
      layout: { visibility: 'visible', 'line-cap': 'round' },
      paint: {
        'line-color': '#7a8794',
        'line-width': 2,
        'line-opacity': 0.4,
        'line-dasharray': [2, 3],
      },
    });

    // Flight connectors — implied speed above any ground transport. Faded
    // coral great-circle arc so a transatlantic hop bows over the pole
    // instead of slicing a Mercator straight line.
    map.addLayer({
      id: 'path-gap-flight',
      type: 'line',
      source: 'path',
      filter: ['==', ['get', 'segment_type'], 'flight-gap'],
      layout: { visibility: 'visible', 'line-cap': 'round' },
      paint: {
        'line-color': '#e88a8a',
        'line-width': 2.5,
        'line-opacity': 0.45,
        'line-dasharray': [2, 2],
      },
    });

    // Activity path trace — solid, speed-coloured. The speed gradient alone
    // conveys mode (walking vs cycling vs transit), so no secondary dashed
    // style is needed.
    map.addLayer({
      id: 'path-line',
      type: 'line',
      source: 'path',
      filter: ['==', ['get', 'segment_type'], 'activity'],
      layout: { visibility: 'visible' },
      paint: {
        'line-color': speedColorExpr(get(theme) === 'light' ? 'light' : 'dark'),
        'line-width': 2.5,
        'line-opacity': 0.75,
      },
    });

    // Heat map layer
    map.addLayer({
      id: 'heat',
      type: 'heatmap',
      source: 'ping-points',
      layout: { visibility: 'none' },
      paint: {
        // Weight each ping by how long it represents (seconds → minutes),
        // so a stationary hour isn't outweighed by a fast flyby with a
        // high sampling rate. interpolate clamps the effective range so
        // extreme dwells don't flatten the colour scale.
        'heatmap-weight': [
          'interpolate',
          ['linear'],
          ['get', 'dwell_s'],
          0,
          0,
          HEATMAP_MAX_DWELL_S,
          HEATMAP_MAX_DWELL_S / 60,
        ],
        'heatmap-intensity': ['interpolate', ['linear'], ['zoom'], 10, 0.5, 16, 1.5],
        'heatmap-radius': ['interpolate', ['linear'], ['zoom'], 10, 8, 16, 25],
        'heatmap-color': [
          'interpolate',
          ['linear'],
          ['heatmap-density'],
          0,
          'rgba(0,0,0,0)',
          0.15,
          '#1a237e',
          0.3,
          '#4a148c',
          0.5,
          '#b71c1c',
          0.7,
          '#ff6f00',
          1,
          '#ffeb3b',
        ],
        'heatmap-opacity': 0.8,
      },
    });

    // Stationary pings as dots (no lines)
    map.addLayer({
      id: 'stationary-points',
      type: 'circle',
      source: 'ping-points',
      filter: ['==', ['get', 'activity_type'], 'stationary'],
      layout: { visibility: 'visible' },
      paint: {
        'circle-radius': ['interpolate', ['linear'], ['zoom'], 10, 2, 16, 4],
        'circle-color': ACTIVITY_COLORS.stationary ?? '#666',
        'circle-opacity': 0.6,
      },
    });

    // Place dots: every place gets a mark of a few pixels whatever its radius,
    // so it can be seen and clicked at city zoom and below. Above the path, so
    // a track through a place does not hide it.
    map.addLayer({
      id: 'place-dots',
      type: 'circle',
      source: 'places',
      layout: { 'circle-sort-key': ['case', isSelectedPlace(), 1, 0] },
      paint: {
        'circle-radius': placeDotRadius(),
        'circle-color': placeDotColor(),
        'circle-stroke-color': haloColor(get(theme) === 'light' ? 'light' : 'dark'),
        'circle-stroke-width': 1.5,
      },
    });

    // Place labels — only at neighbourhood zoom and closer, otherwise they
    // pile up illegibly on country-scale views (Tokyo alone has dozens).
    map.addLayer({
      id: 'place-labels',
      type: 'symbol',
      source: 'places',
      minzoom: PLACE_LABEL_MINZOOM,
      layout: {
        'text-field': ['get', 'name'],
        'text-font': MAP_LABEL_FONT,
        'text-size': 10,
        'text-offset': [0, 1.2],
        'text-anchor': 'top',
        'text-allow-overlap': false,
      },
      paint: {
        'text-color': '#888',
        'text-halo-color': '#111',
        'text-halo-width': 1,
      },
    });

    // Discovered cluster markers
    map.addLayer({
      id: 'cluster-markers',
      type: 'circle',
      source: 'clusters',
      paint: {
        'circle-radius': 10,
        'circle-color': 'rgba(255, 193, 7, 0.3)',
        'circle-stroke-color': '#ffc107',
        'circle-stroke-width': 2,
      },
    });

    // Cluster labels (ping count)
    map.addLayer({
      id: 'cluster-labels',
      type: 'symbol',
      source: 'clusters',
      layout: {
        'text-field': ['concat', ['get', 'total_pings'], 'x'],
        'text-font': MAP_LABEL_FONT,
        'text-size': 9,
        'text-offset': [0, -1.4],
        'text-anchor': 'bottom',
        'text-allow-overlap': true,
      },
      paint: {
        'text-color': '#ffc107',
        'text-halo-color': '#111',
        'text-halo-width': 1,
      },
    });

    // Click handler for clusters (both circle and label layers)
    const handleClusterClick = (
      e: maplibregl.MapMouseEvent & { features?: maplibregl.MapGeoJSONFeature[] },
    ) => {
      if (!e.features?.length || !onClusterClick) return;
      const props = e.features[0].properties;
      const geom = e.features[0].geometry;
      if (geom.type === 'Point') {
        onClusterClick({
          lat: geom.coordinates[1],
          lon: geom.coordinates[0],
          total_pings: props.total_pings,
          first_seen: props.first_seen,
          last_seen: props.last_seen,
        });
      }
    };
    if (!layerHandlersBound) {
      map.on('click', 'cluster-markers', handleClusterClick);
      map.on('click', 'cluster-labels', handleClusterClick);

      map.on('mouseenter', 'cluster-markers', () => {
        if (map) map.getCanvas().style.cursor = 'pointer';
      });
      map.on('mouseleave', 'cluster-markers', () => {
        if (map) map.getCanvas().style.cursor = '';
      });
      map.on('mouseenter', 'cluster-labels', () => {
        if (map) map.getCanvas().style.cursor = 'pointer';
      });
      map.on('mouseleave', 'cluster-labels', () => {
        if (map) map.getCanvas().style.cursor = '';
      });
    }

    // Dismissed cluster zones — gray, sized by radius, restorable on click
    map.addLayer({
      id: 'dismissed-zones',
      type: 'circle',
      source: 'dismissed',
      paint: {
        'circle-radius': [
          'interpolate',
          ['exponential', 2],
          ['zoom'],
          8,
          ['/', ['get', 'radius_meters'], mPerPxBase / 256],
          16,
          ['/', ['get', 'radius_meters'], mPerPxBase / 65536],
          22,
          ['/', ['get', 'radius_meters'], mPerPxBase / 4194304],
        ],
        'circle-color': 'rgba(120, 120, 120, 0.10)',
        'circle-stroke-color': '#888',
        'circle-stroke-width': 1,
        'circle-stroke-opacity': 0.5,
      },
    });

    map.addLayer({
      id: 'dismissed-center',
      type: 'circle',
      source: 'dismissed',
      paint: {
        'circle-radius': 5,
        'circle-color': 'rgba(120, 120, 120, 0.4)',
        'circle-stroke-color': '#888',
        'circle-stroke-width': 1,
      },
    });

    const handleDismissedClick = (
      e: maplibregl.MapMouseEvent & { features?: maplibregl.MapGeoJSONFeature[] },
    ) => {
      if (!e.features?.length || !onDismissedClusterClick) return;
      const props = e.features[0].properties;
      const geom = e.features[0].geometry;
      if (geom.type === 'Point') {
        onDismissedClusterClick({
          id: props.id,
          lat: geom.coordinates[1],
          lon: geom.coordinates[0],
          radius_meters: props.radius_meters,
          dismissed_at: props.dismissed_at,
        });
      }
    };
    if (!layerHandlersBound) {
      map.on('click', 'dismissed-center', handleDismissedClick);
      map.on('click', 'dismissed-zones', handleDismissedClick);
      map.on('mouseenter', 'dismissed-center', () => {
        if (map) map.getCanvas().style.cursor = 'pointer';
      });
      map.on('mouseleave', 'dismissed-center', () => {
        if (map) map.getCanvas().style.cursor = '';
      });
      // One map-level handler rather than one per place layer, so the target
      // can be larger than the dot. Bound on the Map, so it survives setStyle.
      map.on('click', handlePlaceMapClick);
      map.on('mousemove', handlePlaceHover);
      map.on('mouseout', handlePlaceHoverEnd);
      // A wheel zoom moves the dots without a mousemove; the next one re-tests.
      map.on('movestart', () => showHoverName(null));
    }
    layerHandlersBound = true;
  }

  function updateSources() {
    if (!map || !mapLoaded) return;

    const pathSrc = map.getSource('path') as maplibregl.GeoJSONSource;
    const pingSrc = map.getSource('ping-points') as maplibregl.GeoJSONSource;
    const placeSrc = map.getSource('places') as maplibregl.GeoJSONSource;
    const clusterSrc = map.getSource('clusters') as maplibregl.GeoJSONSource;
    const dismissedSrc = map.getSource('dismissed') as maplibregl.GeoJSONSource;

    if (pathSrc) pathSrc.setData(buildPathGeoJSON(pings));
    if (pingSrc)
      pingSrc.setData(buildPingPointsGeoJSON(filterAccuratePings(pings, activeActivityTypes)));
    if (placeSrc) placeSrc.setData(buildPlacesGeoJSON(places));
    if (clusterSrc) clusterSrc.setData(buildClustersGeoJSON(clusters));
    if (dismissedSrc) dismissedSrc.setData(buildDismissedGeoJSON(dismissedClusters));
  }

  // Swap basemap + recolor map-data styling for the active theme. The label
  // halos, place-radius strokes, dismissed-zone strokes, and the speed gradient
  // are tuned for the dark basemap; light tiles need a white halo, lighter
  // strokes, and a darker green→orange band on the track.
  function applyMapTheme(t: 'light' | 'dark') {
    applyBasemapTheme(t);
    applyThemeColors(t);
  }

  // Swap the background tiles. Cheap for a raster provider (two visibility
  // toggles on layers that are both already present); for a vector one it is a
  // whole-style replacement, because a MapLibre style URL carries its own
  // sources, glyphs and sprites and there is no way to hold two at once. That
  // drops every data layer, so they are re-added when the new style settles.
  function applyBasemapTheme(t: 'light' | 'dark') {
    if (!map || !mapLoaded) return;

    if (isRaster(basemap)) {
      const light = t === 'light';
      map.setLayoutProperty(BASEMAP_LIGHT_LAYER, 'visibility', light ? 'visible' : 'none');
      map.setLayoutProperty(BASEMAP_DARK_LAYER, 'visibility', light ? 'none' : 'visible');
      return;
    }

    const url = styleUrlFor(basemap, t);
    if (!url || url === currentStyleUrl) return;
    const previousUrl = currentStyleUrl;
    currentStyleUrl = url;
    mapLoaded = false;

    // `style.load`, not `styledata`. Measured against MapLibre 5 with a real
    // vector style: after setStyle, `styledata` fires exactly once and
    // `isStyleLoaded()` is still false at that point, then never fires again —
    // so waiting for `styledata` with `isStyleLoaded()` true re-arms forever
    // and the data layers are never re-added. The map keeps its new
    // background and silently loses every ping, path and place.
    // `style.load` fires once, after the style is parsed and before its tiles
    // finish, which is exactly when addSource/addLayer become legal again.
    let settled = false;
    const reattach = () => {
      if (!map || settled) return;
      settled = true;
      if (styleFallbackTimer) {
        clearTimeout(styleFallbackTimer);
        styleFallbackTimer = undefined;
      }
      mapLoaded = true;
      addSources();
      addLayers();
      updateSources();
      updateLayerVisibility();
      // The live theme, not the `t` this swap started with. A toggle during
      // the style fetch is applied by the effect re-running on `mapLoaded`,
      // but the colours below would otherwise be painted from the stale value
      // first and briefly disagree with the basemap that just landed.
      applyThemeColors(get(theme) === 'light' ? 'light' : 'dark');
      updateCurrentMarker();
      updateDragMarker();
      if (!hasFittedBounds) {
        fitBounds();
        hasFittedBounds = true;
      }
    };

    // A style that never loads — a 404 on a custom URL, egress blocked —
    // fires `error` and never `style.load`, which would leave `mapLoaded`
    // false forever. setStyle has already discarded the data layers by then,
    // so every later update returns early against a map showing nothing: the
    // same silent failure this change exists to remove.
    //
    // Recovery is on a timer rather than on the `error` event, and that is the
    // point rather than laziness. MapLibre fires `error` for a missing glyph
    // or a single 404 tile too, and one of those can arrive before
    // `style.load` on a style that is loading perfectly well — so acting on
    // the event means classifying it, and getting that wrong tears down a
    // working basemap. A timer needs no classification: if the style did load,
    // `settled` is already true and this does nothing.
    if (styleFallbackTimer) clearTimeout(styleFallbackTimer);
    styleFallbackTimer = setTimeout(() => {
      if (!map || settled) return;
      if (previousUrl && previousUrl !== url) {
        // Go back to the style we know rendered, and re-add there.
        currentStyleUrl = previousUrl;
        map.once('style.load', reattach);
        map.setStyle(previousUrl);
        return;
      }
      // Nothing to fall back to. Release the guard so the rest of the
      // component is not wedged; the basemap stays broken and visibly so.
      settled = true;
      mapLoaded = true;
    }, STYLE_LOAD_TIMEOUT_MS);

    map.once('style.load', reattach);
    map.setStyle(url);
  }

  function applyThemeColors(t: 'light' | 'dark') {
    if (!map || !mapLoaded) return;
    const light = t === 'light';
    const halo = haloColor(t);
    map.setPaintProperty('place-labels', 'text-color', light ? '#444444' : '#888888');
    map.setPaintProperty('place-labels', 'text-halo-color', halo);
    map.setPaintProperty('cluster-labels', 'text-halo-color', halo);
    map.setPaintProperty('place-radius', 'circle-stroke-color', light ? '#9a9aa2' : '#555555');
    map.setPaintProperty('dismissed-zones', 'circle-stroke-color', light ? '#9a9aa2' : '#888888');
    map.setPaintProperty('path-line', 'line-color', speedColorExpr(t));
    if (map.getLayer(POI_LABEL_LAYER)) {
      const poi = poiColors(t);
      map.setPaintProperty(POI_LABEL_LAYER, 'text-color', poi.text);
      map.setPaintProperty(POI_LABEL_LAYER, 'text-halo-color', poi.halo);
    }
    updatePlaceDots(t);
  }

  function updateLayerVisibility() {
    if (!map || !mapLoaded) return;
    map.setLayoutProperty('path-line', 'visibility', showPath ? 'visible' : 'none');
    map.setLayoutProperty('path-gap-sparse', 'visibility', showPath ? 'visible' : 'none');
    map.setLayoutProperty('path-gap-flight', 'visibility', showPath ? 'visible' : 'none');
    map.setLayoutProperty('stationary-points', 'visibility', showPath ? 'visible' : 'none');
    map.setLayoutProperty('heat', 'visibility', showHeat ? 'visible' : 'none');
  }

  function updateCurrentMarker() {
    if (currentMarker) {
      currentMarker.remove();
      currentMarker = undefined;
    }
    if (!map || !currentPosition) return;

    const el = document.createElement('div');
    el.className = 'current-position-marker';
    if (currentSource === 'browser') el.classList.add('browser');
    currentMarker = new maplibregl.Marker({ element: el })
      .setLngLat([currentPosition.lon, currentPosition.lat])
      .addTo(map);
  }

  function updateDragMarker() {
    if (dragMarker) {
      dragMarker.remove();
      dragMarker = undefined;
    }
    if (!map || !selectedPlaceId || !onPlaceMove) return;

    const place = places.find((p) => p.id === selectedPlaceId);
    if (!place) return;

    const el = document.createElement('div');
    el.className = 'place-drag-marker';

    dragMarker = new maplibregl.Marker({ element: el, draggable: true })
      .setLngLat([place.lon, place.lat])
      .addTo(map);

    dragMarker.on('dragend', () => {
      if (!dragMarker) return;
      const lngLat = dragMarker.getLngLat();
      onPlaceMove(place.id, lngLat.lat, lngLat.lng);
    });
  }

  function fitBounds() {
    if (!map || !mapLoaded) return;

    // Priority: activity data > clusters > places
    const activityCoords: [number, number][] = [];
    for (const p of pings) activityCoords.push([p.lon, p.lat]);
    if (currentPosition) activityCoords.push([currentPosition.lon, currentPosition.lat]);

    let allCoords = activityCoords;
    if (allCoords.length === 0) {
      for (const c of clusters) allCoords.push([c.lon, c.lat]);
    }
    if (allCoords.length === 0) {
      for (const p of places) allCoords.push([p.lon, p.lat]);
    }

    if (allCoords.length === 0) return;
    if (allCoords.length === 1) {
      map.setCenter(allCoords[0]);
      map.setZoom(14);
      return;
    }

    // Unwrap longitudes into a continuous frame relative to the first coord,
    // so a trans-Pacific span (e.g. NY -74 .. Tokyo +139) is measured the
    // short way over the Pacific (-74 .. -221) rather than the long way
    // around the globe. Without this the fitted viewport centres over Asia
    // and a great-circle flight arc (which greatCircleArc unwraps the same
    // way) is split at the anti-meridian. Bounds are passed as a raw
    // [[w,s],[e,n]] array so MapLibre doesn't re-normalise the longitudes.
    const ref = allCoords[0][0];
    let west = Infinity,
      east = -Infinity,
      south = Infinity,
      north = -Infinity;
    for (const [lon, lat] of allCoords) {
      let l = lon;
      while (l - ref > 180) l -= 360;
      while (l - ref < -180) l += 360;
      if (l < west) west = l;
      if (l > east) east = l;
      if (lat < south) south = lat;
      if (lat > north) north = lat;
    }
    map.fitBounds(
      [
        [west, south],
        [east, north],
      ],
      { padding: 60, maxZoom: 16, duration: 0 },
    );
  }

  // Imperative refit, bypassing the one-shot hasFittedBounds guard. The
  // history range switcher calls this after loading a new range so the map
  // re-frames (e.g. Manhattan routine -> a trans-Pacific trip) instead of
  // staying on the first-loaded view.
  export function refit() {
    fitBounds();
  }

  onMount(() => {
    // The basemap source is deployment config, so it has to be fetched before
    // the map is built. `basemapOnce` shares one request across every map on
    // the page; a failure leaves `basemap` on the keyless default rather than
    // leaving the user with no map at all.
    let cancelled = false;
    basemapOnce()
      .catch(() => DEFAULT_BASEMAP)
      .then((spec) => {
        if (cancelled) return;
        basemap = spec;
        initMap();
      });
    resizeObserver = new ResizeObserver(() => map?.resize());
    resizeObserver.observe(container);
    return () => {
      cancelled = true;
    };
  });

  onDestroy(() => {
    if (hoverFrame !== 0) cancelAnimationFrame(hoverFrame);
    resizeObserver?.disconnect();
    currentMarker?.remove();
    dragMarker?.remove();
    hoverPopup?.remove();
    map?.remove();
  });

  $effect(() => {
    pings;
    places;
    clusters;
    dismissedClusters;
    activeActivityTypes;
    updateSources();
    if (!hasFittedBounds) {
      fitBounds();
      hasFittedBounds = true;
    }
  });

  $effect(() => {
    showPath;
    showHeat;
    updateLayerVisibility();
  });

  $effect(() => {
    applyMapTheme($theme);
  });

  $effect(() => {
    currentPosition;
    currentSource;
    updateCurrentMarker();
  });

  $effect(() => {
    selectedPlaceId;
    places;
    updateDragMarker();
  });

  $effect(() => {
    selectedPlaceId;
    mapLoaded;
    updatePlaceDots(get(theme) === 'light' ? 'light' : 'dark');
  });

  $effect(() => {
    // Read the reactive flag so this re-runs once the map exists. `map` is a
    // plain `let`, and initMap is now deferred behind a fetch — without this,
    // arriving at /location with picking already active (the store survives
    // navigation) bound no click handler and showed no crosshair, for the life
    // of the page.
    mapLoaded;
    if (!map) return;
    const canvas = map.getCanvas();
    canvas.style.cursor = pickingLocation ? 'crosshair' : '';
    if (pickClickHandler) {
      map.off('click', pickClickHandler);
      pickClickHandler = null;
    }
    if (pickingLocation && onMapClick) {
      const cb = onMapClick;
      pickClickHandler = (e) => cb(e.lngLat.lat, e.lngLat.lng);
      map.on('click', pickClickHandler);
    }
  });
</script>

<div bind:this={container} class="map-container"></div>

<style>
  .map-container {
    width: 100%;
    height: 100%;
    min-height: 300px;
    border-radius: var(--radius-card);
    overflow: hidden;
  }

  /* Current position pulsing marker */
  :global(.current-position-marker) {
    width: 14px;
    height: 14px;
    background: var(--map-marker-live);
    /* The page surface, so the dot keeps a contrasting ring on either theme's tiles. */
    border: 2px solid var(--surface-base);
    border-radius: var(--radius-round);
    box-shadow: 0 0 0 0 rgba(74, 255, 127, 0.4);
    animation: pulse 2s ease-out infinite;
  }

  @keyframes pulse {
    0% {
      box-shadow: 0 0 0 0 rgba(74, 255, 127, 0.5);
    }
    100% {
      box-shadow: 0 0 0 12px rgba(74, 255, 127, 0);
    }
  }

  /* Browser-geolocation fallback marker — orange to differentiate from tracker pings */
  :global(.current-position-marker.browser) {
    background: var(--map-marker-browser);
    box-shadow: 0 0 0 0 rgba(255, 152, 0, 0.4);
    animation: pulse-browser 2s ease-out infinite;
  }

  @keyframes pulse-browser {
    0% {
      box-shadow: 0 0 0 0 rgba(255, 152, 0, 0.5);
    }
    100% {
      box-shadow: 0 0 0 12px rgba(255, 152, 0, 0);
    }
  }

  /* Draggable place marker */
  :global(.place-drag-marker) {
    width: 18px;
    height: 18px;
    /* The selected place's colour, so the marker over its dot reads as the dot. */
    background: var(--map-place-dot-selected);
    border: 2px solid var(--surface-base);
    border-radius: var(--radius-round);
    cursor: grab;
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--map-place-dot-selected) 30%, transparent);
  }

  :global(.place-hover-popup) {
    pointer-events: none;
  }

  :global(.place-hover-popup .maplibregl-popup-content) {
    padding: var(--space-1) var(--space-2);
    background: var(--surface-raised);
    color: var(--text-primary);
    font-size: var(--text-sm);
    border: 1px solid var(--border-default);
    border-radius: var(--radius-sm);
    box-shadow: var(--shadow-md);
  }

  :global(.place-hover-popup .maplibregl-popup-tip) {
    display: none;
  }

  :global(.place-drag-marker:active) {
    cursor: grabbing;
  }

  /* MapLibre controls on the theme's own surfaces. */
  :global(.maplibregl-ctrl-group) {
    background: var(--surface-card) !important;
    border: 1px solid var(--border-default) !important;
    border-radius: 0.4rem !important;
  }

  :global(.maplibregl-ctrl-group button) {
    border-color: var(--border-default) !important;
  }

  :global(.maplibregl-ctrl-group button:not(:disabled):hover) {
    background-color: var(--hover-bg) !important;
  }

  :global(.maplibregl-ctrl-group button span) {
    filter: var(--map-icon-filter);
  }

  .map-container :global(.map-attribution) {
    padding: var(--space-1) var(--space-2);
    border-radius: var(--radius-sm);
    background: color-mix(in srgb, var(--surface-base) 70%, transparent);
    color: var(--text-dim);
    font-size: var(--text-xs);
  }

  .map-container :global(.map-attribution a) {
    color: var(--text-muted);
    text-decoration: none;
  }

  .map-container :global(.map-attribution a:hover) {
    text-decoration: underline;
  }
</style>
