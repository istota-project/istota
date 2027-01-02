/**
 * What `reading.css` owes the reading preferences and a text that runs from
 * right to left. Each rule here is one a later edit breaks without a sign: a
 * size in plain rem looks right until somebody makes the text larger.
 */
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { expect, it } from 'vitest';
import { rules, stripComments } from './cascade';

const source = readFileSync(join(process.cwd(), 'src/lib/styles/reading.css'), 'utf8');
const sheet = rules(source);
const bodyOf = (selector: string) => sheet.find((rule) => rule.selector === selector)?.body ?? '';

it('makes every size grow with the text', () => {
  const sizes = sheet.flatMap((rule) =>
    [...rule.body.matchAll(/font-size:([^;]+);/g)].map((m) => `${rule.selector}:${m[1]}`),
  );
  expect(sizes.length).toBeGreaterThan(4);
  expect(sizes.filter((size) => !size.includes('var(--reading-scale)'))).toEqual([]);
});

it('leaves a preview as it is, whatever the preferences', () => {
  const read = new Set(
    [...bodyOf('.reading-body').matchAll(/var\((--reading-(?:font|size|leading))/g)].map(
      (m) => m[1],
    ),
  );
  expect([...read].sort()).toEqual(['--reading-font', '--reading-leading', '--reading-size']);
  for (const name of read) {
    expect(bodyOf('.reading-body.compact')).toMatch(new RegExp(`${name}:\\s*initial;`));
  }
});

it('names no left or right', () => {
  expect(stripComments(source)).not.toMatch(/\b(left|right)\b/);
});

it('boxes a picture that was not loaded only where the caller counted some', () => {
  const boxes = sheet.filter((rule) => rule.selector.includes('img:not([src])'));
  expect(boxes.length).toBeGreaterThan(0);
  for (const rule of boxes) expect(rule.selector).toMatch(/^\.reading-body\.blocked-pictures /);
});
