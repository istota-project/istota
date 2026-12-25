import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, cleanup, waitFor } from '@testing-library/svelte';
import type { ApiDouble } from '$lib/test/apiDouble';

// MapLibre needs WebGL, which jsdom lacks, so it is replaced at the module
// boundary. Its own attribution control writes a source's line as markup.
const ml = vi.hoisted(() => {
  const maps: FakeMap[] = [];
  const LINE =
    '<img src="x" onerror="x()"> <a href="https://tiles.example.test/" onclick="x()">Example Tiles</a>';
  class FakeMap {
    corners: Record<string, HTMLElement> = {};
    constructor(public options: { container: HTMLElement; attributionControl: boolean }) {
      maps.push(this);
    }
    on() {
      return this;
    }
    once() {
      return this;
    }
    off() {
      return this;
    }
    getStyle() {
      return { sources: { tiles: {} } };
    }
    getSource() {
      return { attribution: LINE };
    }
    addControl(control: { onAdd: (map: unknown) => HTMLElement }, corner: string) {
      const el = control.onAdd(this);
      this.corners[corner] = el;
      this.options.container.append(el);
    }
    resize() {}
    remove() {}
  }
  class NavigationControl {
    onAdd() {
      return document.createElement('div');
    }
  }
  class AttributionControl {
    onAdd() {
      const el = document.createElement('div');
      el.innerHTML = LINE;
      return el;
    }
  }
  return { maps, module: { default: { Map: FakeMap, NavigationControl, AttributionControl } } };
});
vi.mock('maplibre-gl', () => ml.module);

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
const { fillApiDouble } = await import('$lib/test/apiDouble');
await fillApiDouble(api, { basemapOnce: vi.fn(async () => Promise.reject(new Error('offline'))) });

import { mapRequest } from '$lib/basemap';
import LocationMap from './LocationMap.svelte';

beforeEach(() => {
  ml.maps.length = 0;
  vi.stubGlobal(
    'ResizeObserver',
    class {
      observe() {}
      disconnect() {}
    },
  );
});
afterEach(cleanup);

describe('LocationMap', () => {
  it('asks the map host with the origin, which the page policy leaves out', async () => {
    render(LocationMap);
    await waitFor(() => expect(ml.maps).toHaveLength(1));
    const { transformRequest } = ml.maps[0].options as unknown as { transformRequest: unknown };
    expect(transformRequest).toBe(mapRequest);
    expect(mapRequest('https://tiles.example.test/1/2/3.png')).toEqual({
      url: 'https://tiles.example.test/1/2/3.png',
      referrerPolicy: 'strict-origin-when-cross-origin',
    });
  });

  it("draws the tile provider's attribution as text and links in the corner", async () => {
    const { container } = render(LocationMap);
    await waitFor(() => expect(ml.maps).toHaveLength(1));
    expect(ml.maps[0].options.attributionControl).toBe(false);
    const corner = ml.maps[0].corners['bottom-right'];
    expect(corner.textContent?.trim()).toBe('Example Tiles');
    expect(corner.querySelector('a')?.href).toBe('https://tiles.example.test/');
    for (const el of container.querySelectorAll('*')) {
      expect(el.getAttributeNames().filter((name) => name.startsWith('on'))).toEqual([]);
    }
    expect(container.querySelector('img')).toBeNull();
  });
});
