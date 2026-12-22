import siteConfig from '@generated/docusaurus.config';

import movedPages from '../../moved-pages.json';

// The redirect plugin moves whole pages and keeps the hash, so an old link to a
// section arrives on the page's new address with a hash that page may not have.
// `moved-pages.json` says where such a section went.

type MovedPage = {from: string; to: string; anchors?: Record<string, string>};

function trimSlash(path: string): string {
  return path.replace(/\/+$/, '');
}

const targets = new Map<string, string>();
for (const page of movedPages as MovedPage[]) {
  for (const [anchor, target] of Object.entries(page.anchors ?? {})) {
    targets.set(`${trimSlash(page.to)}#${anchor}`, target);
  }
}

function decodeHash(hash: string): string | null {
  try {
    return decodeURIComponent(hash.slice(1));
  } catch {
    return null; // A malformed escape in a typed URL.
  }
}

export function onRouteDidUpdate({location}: {location: Location}): void {
  const anchor = decodeHash(location.hash);
  if (!anchor || document.getElementById(anchor)) return;

  const base = trimSlash(siteConfig.baseUrl);
  const page = trimSlash(location.pathname).slice(base.length);
  const target = targets.get(`${page}#${anchor}`);
  if (!target) return;

  const [targetPage, targetHash] = target.split('#');
  const hash = targetHash ? `#${targetHash}` : '';
  // An entry pointing back at this address would reload it for ever.
  if (trimSlash(targetPage) === page && targetHash === anchor) return;
  window.location.replace(`${base}${trimSlash(targetPage)}/${hash}`);
}
