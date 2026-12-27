import '@testing-library/jest-dom/vitest';
import { afterAll } from 'vitest';

// bits-ui's body scroll lock resets the body style on a *deferred* timer, not
// on unmount: releasing the last lock schedules `resetBodyStyle` for
// `restoreScrollDelay` ms (24 when the caller passes none) so a menu closing
// and another opening in the same tick don't fight over the style. Unmounting
// the last overlay in a test file therefore leaves a timer in flight, and if
// the file ends first, it fires into a torn-down jsdom and throws
// `ReferenceError: document is not defined` as an *unhandled* error — which
// vitest reports against whichever file was running, without failing anything.
// That is the whole flake: intermittent, attributed to an innocent file, and
// invisible in the pass count.
//
// So drain it before teardown. Polling rather than sleeping a fixed 24ms+1,
// because the delay is a caller-supplied value rather than a constant we can
// pin — this waits exactly as long as the pending cleanup actually takes and
// costs nothing in the vast majority of files, which never open an overlay.
//
// The signal is the body's inline style. A lock always writes one
// (`overflow: hidden`, plus `pointer-events: none` a tick later) and the reset
// restores whatever was there before — nothing, in a fresh jsdom. Deliberately
// NOT `--scrollbar-width`, the more specific-looking marker: bits-ui only sets
// that when the viewport actually has a scrollbar, which under jsdom it never
// does, so gating on it would skip every time and fix nothing.
//
// A component still mounted at this point holds its lock and has scheduled
// nothing, so there is no timer to lose — the ceiling is what stops those
// files spinning here for the full budget.
const LOCK_DRAIN_TIMEOUT_MS = 250;
const LOCK_DRAIN_POLL_MS = 5;

afterAll(async () => {
  if (typeof document === 'undefined') return;
  const deadline = Date.now() + LOCK_DRAIN_TIMEOUT_MS;
  while (document.body.getAttribute('style') && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, LOCK_DRAIN_POLL_MS));
  }
});

// jsdom implements no part of the Pointer Capture API, and bits-ui's overlay
// primitives call it unconditionally while opening — so a test that so much as
// clicks a `Select` trigger dies inside the library rather than failing on its
// own assertion. Stubbed as no-ops because capture only decides which element
// keeps receiving a pointer stream jsdom is not simulating anyway.
for (const name of ['setPointerCapture', 'releasePointerCapture'] as const) {
  if (!(name in Element.prototype)) {
    // `writable` defaults to false under defineProperty, which would make a
    // test's own plain reassignment throw in strict mode.
    Object.defineProperty(Element.prototype, name, {
      value: () => {},
      configurable: true,
      writable: true,
    });
  }
}
if (!('hasPointerCapture' in Element.prototype)) {
  Object.defineProperty(Element.prototype, 'hasPointerCapture', {
    value: () => false,
    configurable: true,
    writable: true,
  });
}

// Installed on every Node version, since which `localStorage` a test would get
// differs by version. The prototype methods let `Storage.prototype` be mocked.
class MemoryStorage implements Storage {
  [name: string]: unknown;
  readonly #data = new Map<string, string>();

  get length(): number {
    return this.#data.size;
  }
  clear(): void {
    this.#data.clear();
  }
  getItem(key: string): string | null {
    return this.#data.get(String(key)) ?? null;
  }
  key(index: number): string | null {
    return [...this.#data.keys()][index] ?? null;
  }
  removeItem(key: string): void {
    this.#data.delete(String(key));
  }
  setItem(key: string, value: string): void {
    this.#data.set(String(key), String(value));
  }
}
for (const [name, value] of [
  ['Storage', MemoryStorage],
  ['localStorage', new MemoryStorage()],
  ['sessionStorage', new MemoryStorage()],
] as const) {
  Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
}

// jsdom implements no part of the Web Animations API, and Svelte 5 drives every
// transition through `element.animate` — so a test that renders a component
// which merely *transitions* something dies in the framework rather than on its
// own assertion. It surfaces as an unhandled rejection attributed to whichever
// file was running, which is the same invisible-flake shape as the scroll-lock
// timer above.
//
// The first file to need it was the chat page's, once the offline notice moved
// into `NoticeDrawer` — the drawer slides its band in, so any page rendering an
// `AppShell` with a live notice reaches this.
//
// Finished on arrival: nothing here asserts on a transition's *progress*, only
// on what is on screen once it has run, so a stub that completes immediately is
// the honest one. A test that ever needs the in-between must drive it itself
// rather than loosening this.
if (!('animate' in Element.prototype)) {
  Object.defineProperty(Element.prototype, 'animate', {
    value: () => {
      const animation = {
        cancel: () => {},
        finish: () => {},
        pause: () => {},
        play: () => {},
        reverse: () => {},
        commitStyles: () => {},
        persist: () => {},
        currentTime: 0,
        startTime: 0,
        playbackRate: 1,
        playState: 'finished',
        finished: Promise.resolve(),
        onfinish: null,
        oncancel: null,
        effect: { getComputedTiming: () => ({ duration: 0 }) },
        addEventListener: () => {},
        removeEventListener: () => {},
      };
      // Svelte reads `finished` and also assigns `onfinish`; resolve the
      // microtask so a caller awaiting either is not left hanging.
      queueMicrotask(() => animation.onfinish?.());
      return animation;
    },
    configurable: true,
    writable: true,
  });
}
