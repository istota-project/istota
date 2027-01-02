import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { MAX_HEIGHT, MEASURE_AT, ORIGINAL_SANDBOX } from '$lib/reading/original';
import ReadingOriginal from './ReadingOriginal.svelte';

// jsdom lays nothing out and loads no frame. So the page in the frame, the
// animation frames and the size observer are played here.
let page: Document | null;
let content: (frameHeight: number) => number;
let width: number;
let frames: Map<number, () => void>;
let resized: () => void;
let heights: string[];

function makePage(readyState = 'complete'): Document {
  const made = document.implementation.createHTMLDocument();
  Object.defineProperty(made, 'URL', { value: 'https://istota.example.com/original' });
  Object.defineProperty(made, 'readyState', { value: readyState, configurable: true });
  Object.defineProperty(made.documentElement, 'scrollHeight', {
    get: () => content(parseFloat(theFrame().style.height)),
  });
  return made;
}

const theFrame = () => document.querySelector('iframe')!;

function nextFrame() {
  const due = [...frames.values()];
  frames.clear();
  for (const run of due) run();
}

beforeEach(() => {
  page = null;
  content = () => 900;
  width = 600;
  frames = new Map();
  heights = [];
  let id = 0;
  vi.stubGlobal('requestAnimationFrame', (run: () => void) => {
    frames.set(++id, run);
    return id;
  });
  vi.stubGlobal('cancelAnimationFrame', (gone: number) => frames.delete(gone));
  vi.stubGlobal(
    'ResizeObserver',
    class {
      constructor(run: () => void) {
        resized = run;
      }
      observe() {}
      disconnect() {
        resized = () => {};
      }
    },
  );
  vi.spyOn(HTMLIFrameElement.prototype, 'contentDocument', 'get').mockImplementation(() => page);
  vi.spyOn(HTMLIFrameElement.prototype, 'clientWidth', 'get').mockImplementation(() => width);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function show(src = '/istota/api/original/1') {
  return render(ReadingOriginal, { props: { src, title: 'A letter' } });
}

/** Lets everything that waits run, for as long as it goes on. */
function settle() {
  for (let i = 0; i < 20 && frames.size > 0; i++) {
    nextFrame();
    resized();
    heights.push(theFrame().style.height);
  }
}

describe('the frame', () => {
  it('carries the sandbox, the address and its name', () => {
    show();
    expect(theFrame().getAttribute('sandbox')).toBe(ORIGINAL_SANDBOX);
    expect(theFrame().getAttribute('sandbox')).not.toContain('allow-scripts');
    expect(theFrame().getAttribute('src')).toBe('/istota/api/original/1');
    expect(theFrame().title).toBe('A letter');
  });
});

describe('its height', () => {
  it('is that of the document, before the last picture has loaded', () => {
    show();
    nextFrame();
    expect(theFrame().style.height).toBe('');
    page = makePage('interactive');
    settle();
    expect(theFrame().style.height).toBe('900px');
  });

  it('waits for a document that is still being read', () => {
    page = makePage('loading');
    show();
    nextFrame();
    expect(theFrame().style.height).toBe('');
    Object.defineProperty(page, 'readyState', { value: 'interactive' });
    settle();
    expect(theFrame().style.height).toBe('900px');
  });

  it('does not grow for a page as high as its window', () => {
    content = (frameHeight) => Math.max(frameHeight, 120) + 40;
    page = makePage();
    show();
    settle();
    for (let i = 0; i < 3; i++) {
      fireEvent.load(theFrame());
      settle();
    }
    expect(theFrame().style.height).toBe(`${MEASURE_AT + 40}px`);
    expect(new Set(heights).size).toBe(1);
    expect(page.documentElement.style.overflowY).toBe('hidden');
  });

  it('has a limit, above which the frame scrolls', () => {
    content = () => MAX_HEIGHT + 1;
    page = makePage();
    show();
    settle();
    expect(theFrame().style.height).toBe(`${MAX_HEIGHT}px`);
    expect(page.documentElement.style.overflowY).toBe('');
  });

  it('makes room for a scrollbar below the text', () => {
    vi.spyOn(HTMLIFrameElement.prototype, 'clientHeight', 'get').mockReturnValue(MEASURE_AT);
    page = makePage();
    Object.defineProperty(page.documentElement, 'clientHeight', { get: () => MEASURE_AT - 15 });
    show();
    settle();
    expect(theFrame().style.height).toBe('915px');
  });

  it('holds the place of the page while it measures, and lets go', () => {
    page = makePage();
    show();
    const box = theFrame().parentElement!;
    vi.spyOn(box, 'offsetHeight', 'get').mockReturnValue(700);
    let held = '';
    content = () => {
      held = box.style.minHeight;
      return 900;
    };
    settle();
    expect(held).toBe('700px');
    expect(box.style.minHeight).toBe('');
  });
});

describe('it is measured again', () => {
  beforeEach(() => {
    page = makePage();
    show();
    settle();
    content = () => 1400;
  });

  it.each(['load', 'error'])('when a picture in it says %s', (event) => {
    const picture = page!.body.appendChild(page!.createElement('img'));
    picture.dispatchEvent(new Event(event));
    settle();
    expect(theFrame().style.height).toBe('1400px');
  });

  it('when its width changes', () => {
    width = 390;
    resized();
    settle();
    expect(theFrame().style.height).toBe('1400px');
  });

  it('but not when only its height did', () => {
    resized();
    expect(frames.size).toBe(0);
    expect(theFrame().style.height).toBe('900px');
  });
});

it('reads the next document when the address changes, not the one still there', async () => {
  page = makePage();
  const { rerender } = show();
  settle();
  content = () => 300;
  await rerender({ src: '/istota/api/original/2' });
  nextFrame();
  expect(theFrame().style.height).toBe('900px');
  page = makePage();
  settle();
  expect(theFrame().style.height).toBe('300px');
});

it('leaves nothing running when it goes', () => {
  page = makePage();
  const { unmount } = show();
  settle();
  const picture = page.body.appendChild(page.createElement('img'));
  unmount();
  picture.dispatchEvent(new Event('load'));
  expect(frames.size).toBe(0);

  page = null;
  const waiting = show();
  expect(frames.size).toBe(1);
  waiting.unmount();
  expect(frames.size).toBe(0);
});
