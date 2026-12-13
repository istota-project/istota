import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { rules, styleBlocks } from '$lib/styles/cascade';

const FILE = resolve(process.cwd(), 'src/lib/components/viewer/CsvTable.svelte');

describe('CSV table type size on mobile', () => {
  it('turns text autosizing off, so every cell keeps the table size', () => {
    const source = readFileSync(FILE, 'utf8');
    const bodies = styleBlocks(FILE, source)
      .flatMap((block) => rules(block))
      .filter((rule) => rule.selector.trim() === '.csv-table')
      .map((rule) => rule.body);
    const body = bodies.join(';');
    expect(body).toMatch(/(?:^|[;\s])-webkit-text-size-adjust:\s*100%/);
    expect(body).toMatch(/(?:^|[;\s])text-size-adjust:\s*100%/);
  });
});
