import type { MailAlias } from '$lib/api';
import { findLinks } from '$lib/markdown';

/** Characters of a link's address that are shown before it is cut. */
const LINK_CHARS = 60;

export interface TextPart {
  text: string;
  /** Set on a link; `text` then begins with the host it opens. */
  href?: string;
}

/** What the user calls an alias: their own label, or the service it was made for. */
export function aliasName(alias: MailAlias): string {
  return alias.label || alias.service;
}

/** Whether a refusal says that catch-all mode is off, where nobody has an alias. */
export function isCatchallOff(e: unknown): boolean {
  return (e as { body?: { error?: unknown } | null })?.body?.error === 'catchall_off';
}

function webAddress(text: string): URL | null {
  if (!/^https?:/i.test(text)) return null;
  try {
    return new URL(text);
  } catch {
    return null;
  }
}

/** The host a browser would open, then the path. Read off the parsed address, since
 *  `https://bank.example@evil.example` begins with a name that is not its host. */
function linkText(url: URL): string {
  const rest = url.pathname + url.search + url.hash;
  const text = url.host + (rest === '/' ? '' : rest);
  const chars = Math.max(LINK_CHARS, url.host.length);
  return text.length > chars ? `${text.slice(0, chars)}…` : text;
}

/** A mail's text split around its http and https links, for text nodes and anchors. */
export function mailTextParts(text: string): TextPart[] {
  const parts: TextPart[] = [];
  let at = 0;
  for (const link of findLinks(text)) {
    const url = webAddress(link.url);
    if (!url) continue;
    if (link.start > at) parts.push({ text: text.slice(at, link.start) });
    parts.push({ text: linkText(url), href: url.href });
    at = link.end;
  }
  if (at < text.length) parts.push({ text: text.slice(at) });
  return parts;
}
