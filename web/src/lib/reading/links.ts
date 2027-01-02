/** A link inside somebody else's text opens beside the app, and one to another place in the
 *  text goes there without touching the address. The text is `{@html}`, so both
 *  are decided as the click passes rather than in the markup. */
export function bodyLinks(node: HTMLElement) {
  function goTo(id: string) {
    const target = [...node.querySelectorAll<HTMLElement>('[id]')].find((el) => el.id === id);
    target?.focus({ preventScroll: true });
    target?.scrollIntoView({ block: 'center' });
  }
  function onClick(e: MouseEvent) {
    const link =
      e.target instanceof Element ? e.target.closest<HTMLAnchorElement>('a[href]') : null;
    if (!link) return;
    const href = link.getAttribute('href') ?? '';
    if (href.startsWith('#')) {
      e.preventDefault();
      goTo(href.slice(1));
      return;
    }
    if (!/^https?:$/.test(link.protocol)) return;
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
