import { describe, it, expect, vi } from 'vitest';
import type { Map as MapLibreMap } from 'maplibre-gl';
import { AttributionTextControl, attributionParts, joinAttributions } from './attributionControl';

type Handler = (ev?: unknown) => void;

function fakeMap(attributions: Record<string, string | undefined>) {
  const handlers = new Map<string, Set<Handler>>();
  const state = { attributions, loaded: true };
  const map = {
    getStyle: () =>
      state.loaded
        ? { sources: Object.fromEntries(Object.keys(state.attributions).map((id) => [id, {}])) }
        : undefined,
    getSource: (id: string) => ({ attribution: state.attributions[id] }),
    on: vi.fn((name: string, fn: Handler) => {
      handlers.set(name, (handlers.get(name) ?? new Set()).add(fn));
    }),
    off: vi.fn((name: string, fn: Handler) => {
      handlers.get(name)?.delete(fn);
    }),
  };
  return {
    state,
    map: map as unknown as MapLibreMap,
    fire: (name: string, ev: unknown) => handlers.get(name)?.forEach((fn) => fn(ev)),
    listeners: () => [...handlers.values()].reduce((n, set) => n + set.size, 0),
  };
}

const OSM = '<a href="https://www.openstreetmap.org/copyright">© OpenStreetMap contributors</a>';

describe('attributionParts', () => {
  it('keeps the text and the web links of a provider line', () => {
    expect(
      attributionParts(
        '&copy; <a href="https://www.openstreetmap.org/copyright">OSM</a> &copy; <a href="https://carto.com/">CARTO</a>',
      ),
    ).toEqual([
      { text: '© ', href: '' },
      { text: 'OSM', href: 'https://www.openstreetmap.org/copyright' },
      { text: ' © ', href: '' },
      { text: 'CARTO', href: 'https://carto.com/' },
    ]);
  });

  it('reads plain text and nested markup as text', () => {
    expect(attributionParts('My own tiles')).toEqual([{ text: 'My own tiles', href: '' }]);
    expect(attributionParts('<p>Tiles by <b>Example</b></p>')).toEqual([
      { text: 'Tiles by ', href: '' },
      { text: 'Example', href: '' },
    ]);
  });

  it('shows a link that is not http or https as text', () => {
    for (const href of ['javascript:void 0', 'data:text/html,x', 'mailto:a@example.com', '/x']) {
      expect(attributionParts(`<a href="${href}">Maps</a>`)).toEqual([{ text: 'Maps', href: '' }]);
    }
  });

  it('leaves out elements with no text to read', () => {
    expect(
      attributionParts(
        'A<script>x()</script><style>b{}</style><template>t</template><img src="x">',
      ),
    ).toEqual([{ text: 'A', href: '' }]);
  });
});

describe('joinAttributions', () => {
  it('drops a repeat and one contained in a longer line', () => {
    expect(joinAttributions(['OSM', OSM, 'OSM', ' ', '© OSM and Example'])).toEqual([
      '© OSM and Example',
      OSM,
    ]);
  });
});

describe('AttributionTextControl', () => {
  it('shows every source and the configured line, separated', () => {
    const { map } = fakeMap({ a: OSM, b: 'Example Tiles', overlay: undefined });
    const el = new AttributionTextControl('Hosted by Example').onAdd(map);
    expect(el.textContent).toBe('Example Tiles | Hosted by Example | © OpenStreetMap contributors');
    const link = el.querySelector('a')!;
    expect(link.href).toBe('https://www.openstreetmap.org/copyright');
    expect(link.target).toBe('_blank');
    expect(link.rel).toBe('noopener noreferrer');
  });

  it('follows the sources as they load, and keeps the line while a new style loads', () => {
    const { map, state, fire } = fakeMap({ tiles: undefined });
    const el = new AttributionTextControl().onAdd(map);
    expect(el.hidden).toBe(true);
    state.attributions = { tiles: OSM };
    fire('sourcedata', { dataType: 'source', sourceDataType: 'content' });
    expect(el.hidden).toBe(true);
    fire('sourcedata', { dataType: 'source', sourceDataType: 'metadata' });
    expect(el.hidden).toBe(false);
    expect(el.textContent).toBe('© OpenStreetMap contributors');
    state.loaded = false;
    fire('styledata', { dataType: 'style' });
    expect(el.textContent).toBe('© OpenStreetMap contributors');
    state.loaded = true;
    state.attributions = { tiles: 'Another provider' };
    fire('styledata', { dataType: 'style' });
    expect(el.textContent).toBe('Another provider');
  });

  it('takes its element and its listeners away', () => {
    const { map, listeners } = fakeMap({ a: OSM });
    const control = new AttributionTextControl();
    const host = document.createElement('div');
    host.append(control.onAdd(map));
    expect(listeners()).toBe(2);
    control.onRemove();
    expect(host.childNodes).toHaveLength(0);
    expect(listeners()).toBe(0);
  });
});
