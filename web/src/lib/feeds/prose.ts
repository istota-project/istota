/** Actions for a post's sanitized HTML. */

/** A link inside a post opens beside the app. The body is `{@html}`, so the
 *  target is set as the click passes rather than in the markup. */
export function externalLinks(node: HTMLElement) {
  function onClick(e: MouseEvent) {
    const link =
      e.target instanceof Element ? e.target.closest<HTMLAnchorElement>('a[href]') : null;
    if (!link || !/^https?:$/.test(link.protocol)) return;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
  }
  node.addEventListener('click', onClick);
  return {
    destroy() {
      node.removeEventListener('click', onClick);
    },
  };
}

/** Reports whether `node` is cutting its first child's content short, again
 *  whenever either changes size: a picture in the body arrives late. */
export function watchClipped(node: HTMLElement, report: (clipped: boolean) => void) {
  if (typeof ResizeObserver === 'undefined') return;
  const observer = new ResizeObserver(() => report(node.scrollHeight > node.clientHeight + 1));
  observer.observe(node);
  if (node.firstElementChild) observer.observe(node.firstElementChild);
  return {
    destroy() {
      observer.disconnect();
    },
  };
}
