// The way back to Istota, for a window with no Back button of its own.

import { isPublicPage } from '$lib/publicPages';
import { isNativeShell } from '$lib/platform/native';
import { isStandalone } from '$lib/viewport';
import { base } from './app-paths';

const RELICS = `${base}/files?view=relics`;

/** The page of the app this one was opened from, or null when it was opened some other way. */
function openedFrom(): string | null {
  // WebKit has no referrer after a reload, so the first opening leaves it here.
  const kept: unknown = history.state?.openedFrom;
  if (typeof kept === 'string') return kept;
  if (!document.referrer) return null;
  const from = new URL(document.referrer);
  const { pathname } = from;
  if (from.origin !== location.origin || !pathname.startsWith(`${base}/`)) return null;
  if (pathname.startsWith(`${base}/relics/`) || isPublicPage(pathname, base)) return null;
  const address = pathname + from.search;
  history.replaceState({ openedFrom: address }, '');
  return address;
}

/**
 * Where Back goes, or null where the window has a Back of its own. The iOS app
 * has none, and neither has Istota on a phone's home screen. A relic's own icon
 * there starts on the relic, so nothing is behind it.
 *
 * An address and not `history.back()`: the frame's page can add entries to the
 * history, and going back would then stay inside the frame.
 */
export function wayBack(): string | null {
  if (isNativeShell()) return openedFrom() ?? RELICS;
  return isStandalone() ? openedFrom() : null;
}
