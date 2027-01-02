/** A link inside somebody else's text opens beside the app. The text is
 *  `{@html}`, so the target is set as the click passes rather than in the
 *  markup. */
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
