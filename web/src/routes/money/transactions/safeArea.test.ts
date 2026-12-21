import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

/**
 * Read out of the source: jsdom applies no stylesheet, so a computed padding
 * would be empty with or without the rule (see chat's offlineBanner test).
 */
const source = readFileSync(
  resolve(dirname(fileURLToPath(import.meta.url)), '+page.svelte'),
  'utf8',
);

function rule(selector: string): string {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const match = source.match(new RegExp(`\\n {2}${escaped} \\{([\\s\\S]*?)\\n {2}\\}`));
  expect(match, `${selector} rule not found in +page.svelte`).not.toBeNull();
  return match![1];
}

describe('transactions bottom safe area', () => {
  it('keeps the pinned pagination bar off the home indicator', () => {
    expect(rule('.txn-pages')).toMatch(/padding-bottom:\s*var\(--safe-bottom\)/);
  });

  it('insets the scroller only when nothing is pinned under it', () => {
    expect(rule('.txn-scroll')).not.toMatch(/safe-bottom/);
    expect(rule('.txn-scroll:last-child')).toMatch(
      /padding-bottom:\s*max\(var\(--space-2\),\s*var\(--safe-bottom\)\)/,
    );
  });
});
