<script lang="ts">
  import { MAX_HEIGHT, MEASURE_AT, ORIGINAL_SANDBOX } from '$lib/reading/original';

  let {
    src,
    title,
  }: {
    /** The route that serves the document, with its own content policy. */
    src: string;
    /** What the frame shows, for a screen reader. */
    title: string;
  } = $props();

  let box: HTMLDivElement | undefined = $state();
  let frame: HTMLIFrameElement | undefined = $state();
  // The document being read. It outlives a change of `src`, so the next one is
  // told from the one still on the page.
  let shown: Document | null = null;

  function fit(box: HTMLDivElement, frame: HTMLIFrameElement) {
    const root = frame.contentDocument?.documentElement;
    if (!root) return;
    // Held open meanwhile, or the page would scroll up by what the frame gives
    // away for the measurement.
    box.style.minHeight = `${box.offsetHeight}px`;
    frame.style.height = `${MEASURE_AT}px`;
    // No scrollbar takes width from the text meanwhile. And afterwards a part as
    // high as the window, which grows with the frame, leaves nothing to scroll.
    root.style.overflowY = 'hidden';
    const scrollbar = Math.max(frame.clientHeight - root.clientHeight, 0);
    const height = root.scrollHeight + scrollbar;
    frame.style.height = `${Math.min(height, MAX_HEIGHT)}px`;
    if (height > MAX_HEIGHT) root.style.overflowY = '';
    box.style.minHeight = '';
  }

  function follow(box: HTMLDivElement, frame: HTMLIFrameElement) {
    let measuring = 0;
    let looking = 0;
    let width = frame.clientWidth;

    function measure() {
      if (measuring) return;
      measuring = requestAnimationFrame(() => {
        measuring = 0;
        fit(box, frame);
      });
    }
    function forget() {
      shown?.removeEventListener('load', measure, true);
      shown?.removeEventListener('error', measure, true);
    }
    function read(found: Document) {
      if (found !== shown) {
        forget();
        shown = found;
        // A picture's load does not bubble, so it is caught on the way down.
        found.addEventListener('load', measure, true);
        found.addEventListener('error', measure, true);
      }
      measure();
    }
    // The frame's own load waits for the slowest picture, and the text is there
    // long before that.
    function look() {
      const found = frame.contentDocument;
      const ready = found && found.URL !== 'about:blank' && found.readyState !== 'loading';
      if (ready && found !== shown) read(found);
      else looking = requestAnimationFrame(look);
    }
    function onLoad() {
      cancelAnimationFrame(looking);
      if (frame.contentDocument) read(frame.contentDocument);
    }

    frame.addEventListener('load', onLoad);
    look();

    // Our own change of height arrives here too, and must not start another.
    const observer =
      typeof ResizeObserver === 'undefined'
        ? null
        : new ResizeObserver(() => {
            if (frame.clientWidth === width) return;
            width = frame.clientWidth;
            if (shown) measure();
          });
    observer?.observe(frame);

    return () => {
      frame.removeEventListener('load', onLoad);
      forget();
      observer?.disconnect();
      cancelAnimationFrame(measuring);
      cancelAnimationFrame(looking);
    };
  }

  $effect(() => {
    void src;
    if (box && frame) return follow(box, frame);
  });
</script>

<div bind:this={box}>
  <iframe bind:this={frame} {src} {title} sandbox={ORIGINAL_SANDBOX}></iframe>
</div>

<style>
  iframe {
    display: block;
    width: 100%;
    /* Until the first measurement, so the page below does not jump. */
    height: 20rem;
    border: 0;
    border-radius: var(--radius-sm);
  }
</style>
