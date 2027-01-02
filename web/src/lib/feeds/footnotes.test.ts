import { describe, expect, it } from 'vitest';
import { withFootnotes } from './footnotes';

function parse(html: string): HTMLElement {
  const body = document.createElement('div');
  body.innerHTML = withFootnotes(html, 7);
  return body;
}

/** What a reader gets: where each reference leads, and what each note says. */
function summary(html: string) {
  const body = parse(html);
  const text = (el: Element) => (el.textContent ?? '').replace(/\s+/g, ' ').trim();
  return {
    references: [...body.querySelectorAll('.footnote-ref a')].map((a) => [
      a.textContent,
      text(body.querySelector(a.getAttribute('href')!)!),
    ]),
    notes: [...body.querySelectorAll('.footnotes > ol > li')].map(text),
  };
}

const LINKED = {
  references: [
    ['1', 'First note. ↩\uFE0E'],
    ['2', 'Second note. ↩\uFE0E'],
  ],
  notes: ['First note. ↩\uFE0E', 'Second note. ↩\uFE0E'],
};

describe('footnotes', () => {
  it.each([
    [
      'superscript characters, and a number beside each note',
      `<p>A tide<span>¹</span> and a moon.<span>²</span></p>
       <div><span>1</span><div><p>First note.</p></div></div>
       <div><span>2</span><div><p>Second note.</p></div></div>`,
    ],
    [
      'bracketed links, and a bracketed number in each note',
      `<div><p>A tide<sup><a href="#footnote-1">[1]</a></sup> and a moon.<sup><a href="#footnote-2">[2]</a></sup></p>
       <div><p>[1] First note.</p></div><div><p>[2] Second note.</p></div><p>Unsubscribe</p></div>`,
    ],
    [
      'linked numbers, and a list with arrows back',
      `<p>A tide<sup><a href="https://example.com/a#fn1">1</a></sup> and a moon.<sup><a href="https://example.com/a#fn2">2</a></sup></p>
       <hr><ol><li><p>First note. <a href="https://example.com/a#r1">↩</a></p></li>
       <li>Second note. <a href="https://example.com/a#r2"></a></li></ol>`,
    ],
    [
      'linked numbers on both sides',
      `<p>A tide<a href="#footnote-1">1</a> and a moon.<a href="#footnote-2">2</a></p>
       <div><a href="#anchor-1">1</a><div><p>First note.</p></div></div>
       <div><a href="#anchor-2">2</a><div><p>Second note.</p></div></div>`,
    ],
    [
      'notes that are paragraphs opening with a superscript',
      `<p>A tide<sup>1</sup> and a moon.<sup>2</sup></p>
       <p><sup>1</sup> First note.</p><p><sup>2</sup> Second note.</p>`,
    ],
  ])('come out the same from %s', (_, html) => {
    expect(summary(html)).toEqual(LINKED);
  });

  it('keep every paragraph of a note and the text around the notes', () => {
    const body = parse(
      `<p>A tide<sup>1</sup> and a moon.<sup>2</sup></p>
       <p>[1] First note.</p><p>It goes on.</p><p>[2] Second note.</p><p>Goodbye</p>`,
    );
    const items = body.querySelectorAll('.footnotes li');
    expect([...items[0].children].map((el) => el.textContent)).toEqual([
      'First note.',
      'It goes on. ↩\uFE0E',
    ]);
    expect(body.lastElementChild?.textContent).toBe('Goodbye');
  });

  it('give a repeated reference the same note and lead back to the first', () => {
    const body = parse(
      `<p>A tide<sup>1</sup>, and again.<sup>1</sup></p><div><p>[1] Only note.</p></div>`,
    );
    const links = [...body.querySelectorAll('.footnote-ref a')];
    expect(links.map((a) => a.getAttribute('href'))).toEqual(['#fn-7-1', '#fn-7-1']);
    expect(body.querySelector('.footnotes a')?.getAttribute('href')).toBe(`#${links[0].id}`);
    expect(links[1].id).toBe('');
  });

  it('are told from an exponent where the references are links', () => {
    const body = parse(
      `<p>A tide<sup><a href="#a">1</a></sup> over 9 m<sup>2</sup>.<sup><a href="#b">2</a></sup></p>
       <p>[1] First note.</p><p>[2] Second note.</p>`,
    );
    expect(body.querySelectorAll('.footnote-ref')).toHaveLength(2);
    expect(body.querySelector('p')?.textContent).toContain('m2');
  });

  it.each([
    ['there are none', '<p>Plain text, 1 of 2.</p>'],
    ['a superscript is no number', '<p>The 3<sup>rd</sup> and a mark<sup>TM</sup></p>'],
    ['an exponent has no note', '<p>A room of 9 m<sup>2</sup></p><p>[2] Chairs</p>'],
    ['a number in a span is no reference', '<p>Top <span>1</span></p><p>[1] Chair</p>'],
    ['a note is missing', '<p>A<sup>1</sup> B<sup>2</sup></p><p>[1] First note.</p>'],
    ['there is a note too many', '<p>A<sup>1</sup></p><p>[1] First</p><p>[2] Second</p>'],
    ['the last list is not the notes', '<p>A<sup>1</sup></p><ol><li>Milk</li></ol>'],
    ['the notes are rows', '<p>A<sup>1</sup></p><table><tr><td>1</td><td>x</td></tr></table>'],
  ])('leave the post as it came where %s', (_, html) => {
    expect(withFootnotes(html, 7)).toBe(html);
  });
});
