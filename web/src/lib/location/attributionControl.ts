/**
 * A map's attribution, drawn as text and links.
 *
 * The line comes from the tile provider's style as HTML. It is parsed in a
 * document that runs and loads nothing, and only its text and its http(s) links
 * are drawn, so a provider's markup never becomes part of the page. The line is
 * always shown in full: every provider's terms ask for that or accept it.
 */
import type { IControl, Map as MapLibreMap, MapSourceDataEvent } from 'maplibre-gl';
import { linkUrl } from '$lib/feeds/embed';

export interface AttributionPart {
  text: string;
  /** An http(s) address, or `''` for plain text. */
  href: string;
}

const NOT_TEXT = 'script, style, template, noscript, iframe, object, svg, math';

/** The text and links of one provider's attribution HTML. */
export function attributionParts(html: string): AttributionPart[] {
  const parts: AttributionPart[] = [];
  const add = (text: string, href: string) => {
    if (text) parts.push({ text, href });
  };
  const walk = (parent: Node) => {
    for (const node of Array.from(parent.childNodes)) {
      if (node.nodeType === Node.TEXT_NODE) {
        add(node.textContent ?? '', '');
      } else if (node instanceof Element) {
        const href = node.localName === 'a' ? linkUrl(node.getAttribute('href')) : '';
        if (href) add(node.textContent ?? '', href);
        else walk(node);
      }
    }
  };
  const doc = new DOMParser().parseFromString(html, 'text/html');
  for (const el of doc.querySelectorAll(NOT_TEXT)) el.remove();
  walk(doc.body);
  return parts;
}

/** Each distinct attribution, without one a longer line already contains. */
export function joinAttributions(lines: string[]): string[] {
  const distinct = [...new Set(lines.filter((line) => line.trim()))];
  distinct.sort((a, b) => a.length - b.length);
  return distinct.filter((line, i) => !distinct.slice(i + 1).some((other) => other.includes(line)));
}

function sourceAttributions(map: MapLibreMap): string[] | null {
  // Undefined while a style loads, whatever its type says.
  const style = map.getStyle() as ReturnType<MapLibreMap['getStyle']> | undefined;
  if (!style) return null;
  const lines: string[] = [];
  for (const id of Object.keys(style.sources)) {
    const attribution = map.getSource(id)?.attribution;
    if (typeof attribution === 'string') lines.push(attribution);
  }
  return lines;
}

/** `configured` is the operator's own line, shown beside what the sources say. */
export class AttributionTextControl implements IControl {
  private map: MapLibreMap | undefined;
  private readonly element = document.createElement('div');
  private drawn = '';

  constructor(private readonly configured = '') {
    this.element.className = 'maplibregl-ctrl map-attribution';
    this.element.hidden = true;
  }

  onAdd(map: MapLibreMap): HTMLElement {
    this.map = map;
    this.draw();
    map.on('styledata', this.draw);
    map.on('sourcedata', this.sourceChanged);
    return this.element;
  }

  onRemove(): void {
    this.element.remove();
    this.map?.off('styledata', this.draw);
    this.map?.off('sourcedata', this.sourceChanged);
    this.map = undefined;
  }

  private sourceChanged = (event: MapSourceDataEvent) => {
    // A source has its attribution once its metadata is in; the rest are tiles.
    if (event.sourceDataType === 'metadata') this.draw();
  };

  private draw = () => {
    const found = this.map && sourceAttributions(this.map);
    if (!found) return;
    const lines = joinAttributions([...found, this.configured]);
    const next = lines.join('\n');
    if (next === this.drawn) return;
    this.drawn = next;
    const nodes: (Node | string)[] = [];
    for (const line of lines) {
      if (nodes.length) nodes.push(' | ');
      for (const part of attributionParts(line)) nodes.push(part.href ? link(part) : part.text);
    }
    this.element.replaceChildren(...nodes);
    this.element.hidden = nodes.length === 0;
  };
}

function link(part: AttributionPart): HTMLAnchorElement {
  const a = document.createElement('a');
  a.href = part.href;
  a.target = '_blank';
  a.rel = 'noopener noreferrer';
  a.textContent = part.text;
  return a;
}
