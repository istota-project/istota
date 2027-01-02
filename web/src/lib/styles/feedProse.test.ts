import { readFileSync } from 'node:fs';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

const css = readFileSync(path.resolve('src/lib/styles/feedProse.css'), 'utf8');

function figureMargin(figure: string): string {
  document.body.innerHTML = `<div class="feed-prose"><p>Before</p>${figure}<p>After</p></div>`;
  return getComputedStyle(document.querySelector('figure')!).marginBottom;
}

describe('the gap between a caption and the text after it', () => {
  let sheet: HTMLStyleElement;

  beforeEach(() => {
    sheet = document.createElement('style');
    // jsdom resolves no custom property inside a shorthand.
    sheet.textContent = css.replace(/var\(--space-(\d+)\)/g, (_, step) => `${Number(step) * 4}px`);
    document.head.append(sheet);
  });
  afterEach(() => {
    sheet.remove();
    document.body.innerHTML = '';
  });

  it('is the same whether or not the picture was lifted out of the figure', () => {
    const withPicture = figureMargin(
      '<figure><img src="a.jpg"><figcaption>Credit</figcaption></figure>',
    );
    expect(withPicture).toBe('16px');
    expect(figureMargin('<figure><figcaption>Credit</figcaption></figure>')).toBe(withPicture);
  });

  it('is kept by a caption with no figure around it', () => {
    document.body.innerHTML =
      '<div class="feed-prose"><div><a href="#"><img src="a.jpg"></a><figcaption>Credit</figcaption><p>After</p></div></div>';
    expect(getComputedStyle(document.querySelector('figcaption')!).marginBottom).toBe('16px');
  });

  it('is not left behind by a figure with nothing in it', () => {
    expect(figureMargin('<figure></figure>')).toBe('4px');
    expect(figureMargin('<figure><figcaption></figcaption></figure>')).toBe('4px');
  });
});
