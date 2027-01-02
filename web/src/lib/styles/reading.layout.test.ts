import { readFileSync } from 'node:fs';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

const css = readFileSync(path.resolve('src/lib/styles/reading.css'), 'utf8');

function figureMargin(figure: string): string {
  document.body.innerHTML = `<div class="reading-body"><p>Before</p>${figure}<p>After</p></div>`;
  return getComputedStyle(document.querySelector('figure')!).marginBottom;
}

function margins(html: string, selector: string): number[] {
  document.body.innerHTML = `<div class="reading-body"><p>Before</p>${html}</div>`;
  const style = getComputedStyle(document.querySelector(`.reading-body ${selector}`)!);
  return [style.marginTop, style.marginBottom].map((value) => parseFloat(value) || 0);
}

let sheet: HTMLStyleElement;

beforeEach(() => {
  sheet = document.createElement('style');
  // jsdom resolves no custom property inside a shorthand.
  sheet.textContent = css.replace(
    /var\(--(?:reading-)?space-(\d+)\)/g,
    (_, step) => `${Number(step) * 4}px`,
  );
  document.head.append(sheet);
});
afterEach(() => {
  sheet.remove();
  document.body.innerHTML = '';
});

describe('the gap between a caption and the text after it', () => {
  it('is the same whether or not the picture was lifted out of the figure', () => {
    const withPicture = figureMargin(
      '<figure><img src="a.jpg"><figcaption>Credit</figcaption></figure>',
    );
    expect(withPicture).toBe('16px');
    expect(figureMargin('<figure><figcaption>Credit</figcaption></figure>')).toBe(withPicture);
  });

  it('is kept by a caption with no figure around it', () => {
    document.body.innerHTML =
      '<div class="reading-body"><div><a href="#"><img src="a.jpg"></a><figcaption>Credit</figcaption><p>After</p></div></div>';
    expect(getComputedStyle(document.querySelector('figcaption')!).marginBottom).toBe('16px');
  });

  it('is not left behind by a figure with nothing in it', () => {
    expect(figureMargin('<figure></figure>')).toBe('4px');
    expect(figureMargin('<figure><figcaption></figcaption></figure>')).toBe('4px');
  });
});

describe('mail that uses divs for its blocks', () => {
  it.each([
    ['a paragraph', '<p id="x">Text</p>'],
    ['a list', '<ol id="x"><li>One</li></ol>'],
    ['a quote', '<blockquote id="x">Words</blockquote>'],
  ])('sets %s as far below a label as below a heading', (_, block) => {
    const [, belowHeading] = margins('<h2>Title</h2>', 'h2');
    const html = `<div><div><div>Label</div></div><div>${block}</div></div>`;
    expect(margins(html, '#x')[0]).toBe(belowHeading);
  });

  it('spaces a div that holds only a picture, and not what is around it', () => {
    const html =
      '<div id="outer"><div id="pic"><a href="#"><img src="a.jpg"></a></div><p>Text</p></div>';
    expect(margins(html, '#pic')).toEqual([8, 12]);
    expect(margins(html, '#outer')).toEqual([0, 0]);
  });

  it('keeps stacked lines together', () => {
    expect(margins('<div id="a">A name</div><div id="b">A date</div>', '#b')).toEqual([0, 0]);
  });

  it('adds nothing above what the post opens with', () => {
    document.body.innerHTML =
      '<div class="reading-body"><div><div><p id="x">First</p><p id="y">Second</p></div></div></div>';
    const top = (id: string) => getComputedStyle(document.getElementById(id)!).marginTop;
    expect([top('x'), top('y')]).toEqual(['0px', '8px']);
  });
});

it('sets a list further from the text after it than its items from each other', () => {
  const html =
    '<ul id="list"><li>One<ul id="inner"><li>Two</li></ul></li><li id="b">Three</li></ul>';
  document.body.innerHTML = `<div class="reading-body"><p>Before</p>${html}<p>After</p></div>`;
  const style = (id: string) => getComputedStyle(document.getElementById(id)!);
  expect(style('b').marginTop).toBe('8px');
  expect(style('list').marginBottom).toBe('16px');
  expect(style('inner').marginBottom).not.toBe('16px');
});
