/** Footnotes in a post's sanitized HTML, drawn in one form whoever sent it.
 *
 *  The sanitizer strips ids and classes, so a reference and its note are matched
 *  by their number, and never by the publisher: references counting 1 to N in the
 *  text, then N notes in the same order below the last of them. A post where the
 *  two do not line up is returned as it came. */

const SUPERSCRIPTS = '⁰¹²³⁴⁵⁶⁷⁸⁹';
const SUPERSCRIPT = `[${SUPERSCRIPTS}]{1,3}`;

const REFERENCE = new RegExp(`^\\s*(?:\\[(\\d{1,3})\\]|(\\d{1,3})|(${SUPERSCRIPT}))\\s*$`);
/** A note's label: a number alone in its element, or one set off from the text after it. */
const LABEL = new RegExp(`^\\s*(?:\\[(\\d{1,3})\\]|(\\d{1,3})[.)]?\\s*$|(${SUPERSCRIPT}))\\s*`);

/** An arrow back to the text, or a link whose arrow was an image. */
const ARROW = /^[^\p{L}\p{N}]*$|^\s*[↩↑]/u;

const NOTE_BLOCKS = ['P', 'DIV', 'SECTION', 'ASIDE'];

interface Notes {
  items: Node[][];
  /** The node the rebuilt notes go in front of. */
  at: Element;
  /** What the notes were in, to take out once they have moved. */
  emptied: Element[];
}

function numberIn(match: RegExpExecArray | null): number | null {
  if (!match) return null;
  const digits =
    match[1] ?? match[2] ?? [...match[3]].map((digit) => SUPERSCRIPTS.indexOf(digit)).join('');
  return Number(digits);
}

function referenceNumber(el: Element): number | null {
  const match = REFERENCE.exec(el.textContent ?? '');
  // A plain number in a span is a note's label, a page number or a price.
  if (el.tagName === 'SPAN' && !match?.[3]) return null;
  return numberIn(match);
}

function isLinked(el: Element): boolean {
  return el.tagName === 'A' || !!el.querySelector('a');
}

function findReferences(root: HTMLElement): { el: Element; n: number }[] {
  const found: { el: Element; n: number }[] = [];
  for (const el of root.querySelectorAll('sup, span, a[href*="#"]')) {
    if (found.at(-1)?.el.contains(el) || el.parentElement?.closest('a')) continue;
    const n = referenceNumber(el);
    if (n !== null) found.push({ el, n });
  }
  // Where references are links, a bare superscript is an exponent.
  const linked = found.filter((ref) => isLinked(ref.el));
  const candidates = linked.length ? linked : found;

  const references = [];
  let count = 0;
  for (const ref of candidates) {
    if (ref.n === count + 1) count = ref.n;
    if (ref.n >= 1 && ref.n <= count) references.push(ref);
  }
  return references;
}

function follows(node: Node, other: Node): boolean {
  return !!(other.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING);
}

/** A list with an item per reference, each with a link back. */
function listedNotes(root: HTMLElement, last: Element, count: number): Notes | null {
  const list = [...root.querySelectorAll('ol')].filter((ol) => follows(ol, last)).at(-1);
  const items = list ? [...list.children] : [];
  if (!list || items.length !== count) return null;
  const arrows = items.map((item) =>
    [...item.querySelectorAll('a[href*="#"]')].filter((a) => ARROW.test(a.textContent ?? '')),
  );
  if (arrows.some((links) => links.length === 0)) return null;
  for (const arrow of arrows.flat()) arrow.remove();
  return { items: items.map((item) => [...item.childNodes]), at: list, emptied: [list] };
}

function textNodesAfter(root: HTMLElement, el: Element): Text[] {
  const walker = root.ownerDocument.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  walker.currentNode = el;
  const texts: Text[] = [];
  while (walker.nextNode()) {
    const text = walker.currentNode as Text;
    if (text.data.trim() && !el.contains(text)) texts.push(text);
  }
  return texts;
}

/** The largest element that opens with `label` and holds none of `others`. */
function blockOf(label: Text, others: Node[], root: HTMLElement): Element | null {
  let block: Element | null = null;
  for (let el = label.parentElement; el && el !== root; el = el.parentElement) {
    if (!opensWith(el, label)) break;
    if (others.some((other) => el.contains(other))) break;
    block = el;
  }
  return block && NOTE_BLOCKS.includes(block.tagName) ? block : null;
}

function opensWith(el: Element, label: Text): boolean {
  const walker = el.ownerDocument.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const text = walker.currentNode as Text;
    if (text.data.trim()) return text === label;
  }
  return false;
}

/** Blocks that open with the numbers 1 to N, side by side. */
function labelledNotes(root: HTMLElement, last: Element, count: number): Notes | null {
  const labels: Text[] = [];
  for (const text of textNodesAfter(root, last)) {
    if (numberIn(LABEL.exec(text.data)) !== labels.length + 1) continue;
    if (!blockOf(text, [last], root)) continue;
    labels.push(text);
  }
  if (labels.length !== count) return null;

  const blocks: Element[] = [];
  for (const label of labels) {
    const block = blockOf(label, [last, ...labels.filter((other) => other !== label)], root);
    if (!block || (blocks.length && block.parentNode !== blocks[0].parentNode)) return null;
    blocks.push(block);
  }

  for (const label of labels) {
    const holder = label.parentElement;
    label.data = label.data.replace(LABEL, '');
    if (holder && !blocks.includes(holder) && !holder.textContent?.trim()) holder.remove();
  }
  const items = blocks.map((block, i) => {
    let inner: Element = block;
    while (inner.children.length === 1 && inner.children[0].tagName === 'DIV') {
      if (inner.textContent?.trim() !== inner.children[0].textContent?.trim()) break;
      inner = inner.children[0];
    }
    const nodes: Node[] = inner.tagName === 'P' ? [inner] : [...inner.childNodes];
    // A note of several paragraphs has the rest of them beside the labelled one.
    if (i < blocks.length - 1) {
      for (let next = block.nextSibling; next && next !== blocks[i + 1]; next = next.nextSibling) {
        nodes.push(next);
      }
    }
    return nodes;
  });
  return { items, at: blocks[0], emptied: blocks.filter((block) => block.tagName !== 'P') };
}

export function withFootnotes(html: string, key: string | number): string {
  const root = new DOMParser().parseFromString(html, 'text/html').body;
  const references = findReferences(root);
  const count = Math.max(0, ...references.map((ref) => ref.n));
  const last = references.find((ref) => ref.n === count)?.el;
  if (!last) return html;
  const notes = listedNotes(root, last, count) ?? labelledNotes(root, last, count);
  if (!notes) return html;

  const doc = root.ownerDocument;
  const noteId = (n: number) => `fn-${key}-${n}`;
  const referenceId = (n: number) => `fnref-${key}-${n}`;
  const link = (to: string, text: string, label: string) => {
    const a = doc.createElement('a');
    a.setAttribute('href', `#${to}`);
    a.setAttribute('aria-label', label);
    a.textContent = text;
    return a;
  };

  const section = doc.createElement('section');
  section.className = 'footnotes';
  section.setAttribute('aria-label', 'Footnotes');
  const list = section.appendChild(doc.createElement('ol'));
  notes.at.before(section);
  notes.items.forEach((nodes, i) => {
    const item = list.appendChild(doc.createElement('li'));
    item.id = noteId(i + 1);
    item.tabIndex = -1;
    item.append(...nodes);
    const end = item.lastElementChild;
    const back = link(referenceId(i + 1), '↩\uFE0E', `Back to reference ${i + 1}`);
    (end?.tagName === 'P' && !end.nextSibling?.textContent?.trim() ? end : item).append(' ', back);
  });
  for (const el of notes.emptied) el.remove();

  const seen = new Set<number>();
  for (const { el, n } of references) {
    if (!el.isConnected || section.contains(el)) continue;
    const sup = doc.createElement('sup');
    sup.className = 'footnote-ref';
    const a = sup.appendChild(link(noteId(n), String(n), `Footnote ${n}`));
    if (!seen.has(n)) a.id = referenceId(n);
    seen.add(n);
    el.replaceWith(sup);
  }
  return root.innerHTML;
}
