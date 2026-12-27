// What a relic's page may say to the viewer (`istota/relics/storage.js` sends
// it). The page's author is untrusted: anything that is not exactly one of the
// four messages is dropped.

export type StorageChange =
  { type: 'set'; key: string; value: string } | { type: 'remove'; key: string } | { type: 'clear' };

export type PageMessage = StorageChange | { type: 'open'; url: string };

export function pageMessage(data: unknown): PageMessage | null {
  if (typeof data !== 'object' || data === null) return null;
  const { type, key, value, url } = data as Record<string, unknown>;
  switch (type) {
    case 'set':
      return typeof key === 'string' && typeof value === 'string' ? { type, key, value } : null;
    case 'remove':
      return typeof key === 'string' ? { type, key } : null;
    case 'clear':
      return { type };
    case 'open':
      return typeof url === 'string' ? { type, url } : null;
    default:
      return null;
  }
}

export interface OutsideLink {
  href: string;
  /** Where it goes: the host, or the person a mail link writes to. */
  place: string;
}

/** The address a page asks to open, or null for one the viewer does not open. */
export function outsideLink(url: string): OutsideLink | null {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
    return { href: parsed.href, place: parsed.host };
  }
  if (parsed.protocol === 'mailto:') return { href: parsed.href, place: parsed.pathname };
  return null;
}
