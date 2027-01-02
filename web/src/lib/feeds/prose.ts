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
