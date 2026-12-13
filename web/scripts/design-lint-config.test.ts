import { describe, expect, it } from 'vitest';
import { RULES, scanSource } from '@minot/ui/lint';
import config from '../design-lint.config.mjs';

// This app's product rules, run the way minot-lint runs them: minot's rules
// plus the config's extraRules, against the real config file.
const rules = [...RULES, ...config.extraRules];
const source = '<style>\n  :global(.money-x) {\n    color: red;\n  }\n</style>\n';
const stray = (rel: string) =>
  scanSource(rel, source, { rules }).filter((v) => v.rule === 'stray-money-global');

describe('stray-money-global', () => {
  it('flags a money shell class defined outside the money layout', () => {
    expect(stray('src/routes/feeds/+page.svelte')).toHaveLength(1);
  });

  it('allows it in the layout that owns the shell', () => {
    expect(stray('src/routes/money/+layout.svelte')).toEqual([]);
  });
});

describe('flat-section', () => {
  const flat = (markup: string) =>
    scanSource('src/routes/money/x/+page.svelte', markup, { rules }).filter(
      (v) => v.rule === 'flat-section',
    );

  it('flags a flat card', () => {
    expect(flat('<Card variant="flat" title="Statement">\n</Card>\n')).toHaveLength(1);
  });

  it('allows a chart panel marked as one', () => {
    expect(
      flat('<!-- design-lint-allow: a chart panel -->\n<Card as="div" variant="flat">\n</Card>\n'),
    ).toEqual([]);
  });

  it('leaves a default card alone', () => {
    expect(flat('<Card title="Statement">\n</Card>\n')).toEqual([]);
  });
});
