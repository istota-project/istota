import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { blockAfter, readLayer, rules, stripComments, styleBlocks, styleFiles } from './cascade';

// The app half of minot's touchTarget test. The `.touch-target` primitive and
// the library components' targets are minot's; this holds the drift guard over
// this app's files and the app's own controls (chat, the app nav, feeds,
// health).

const SRC = resolve(process.cwd(), 'src');

function handWrittenOverlays(source: string): string[] {
  return rules(source)
    .filter(
      ({ selector, body }) =>
        selector.includes('::before') &&
        /position:\s*absolute\s*;/.test(body) &&
        /translate\(\s*-50%\s*,\s*-50%\s*\)/.test(body) &&
        /(?:width|height):\s*[^;]*\d(?:px|rem)\b/.test(body),
    )
    .map(({ selector }) => selector);
}

describe('hand-written overlay drift guard', () => {
  it('allows no hand-written overlays outside the primitive', () => {
    const found: string[] = [];
    for (const file of styleFiles(SRC)) {
      for (const block of styleBlocks(file, readFileSync(file, 'utf8'))) {
        for (const selector of handWrittenOverlays(block)) {
          found.push(`${file.slice(SRC.length)}: ${selector}`);
        }
      }
    }
    expect(found).toEqual([]);
  });

  it('recognizes both fixed sizes and gap-derived widths without matching decoration', () => {
    const overlay = 'position: absolute; transform: translate(-50%, -50%);';
    expect(
      handWrittenOverlays(`
      @media (pointer: coarse) {
        .fixed::before { ${overlay} width: 2.5rem; height: 44px; }
        .gap :global(.icon-btn)::before { ${overlay} width: calc(100% + var(--gap)); height: 44px; }
        .decoration::before { position: absolute; width: 44px; }
      }
    `),
    ).toEqual(['.fixed::before', '.gap :global(.icon-btn)::before']);
  });
});

describe('migrated touch targets', () => {
  it.each([
    [
      'lib/components/chat/Message.svelte',
      '.turn-action',
      'calc(100% + var(--turn-action-gap))',
      'var(--touch-comfort)',
    ],
    [
      'lib/components/chat/Message.svelte',
      '.send-queued',
      'calc(100% + var(--space-2))',
      'var(--touch-comfort)',
    ],
    ['lib/styles/app-shell.css', '.app-nav .nav-right .nav-icon-btn', '2.5rem', '2.5rem'],
  ])('preserves %s %s dimensions', (file, selector, width, height) => {
    const source = readFileSync(resolve(SRC, file), 'utf8');
    const bodies = styleBlocks(file, source)
      .flatMap(rules)
      .filter((r) => r.selector === selector)
      .map((r) => r.body)
      .join('\n');
    expect(bodies).toContain(`--touch-target-w: ${width};`);
    expect(bodies).toContain(`--touch-target-h: ${height};`);
  });

  it('keeps the nav gap for coarse pointers and narrow windows in the shell layer', () => {
    const shell = stripComments(readLayer('app-shell'));
    const gap = blockAfter(shell, '@media (pointer: coarse), (max-width: 640px)') ?? '';
    expect(blockAfter(gap, '.app-nav .nav-right')).toMatch(/gap:\s*1.25rem;/);
    expect(readLayer('markdown')).not.toContain('.nav-icon-btn');
  });

  it.each([
    ['lib/components/chat/Message.svelte', 'turn-action'],
    ['lib/components/notifications/NotificationBell.svelte', 'nav-icon-btn'],
    ['lib/components/LogoutButton.svelte', 'nav-icon-btn'],
    ['routes/+layout.svelte', 'nav-icon-btn'],
  ])('opts every %s %s call site into the primitive', (file, control) => {
    const source = readFileSync(resolve(SRC, file), 'utf8');
    const classes = [...source.matchAll(/class="([^"]+)"/g)]
      .map((m) => m[1].split(' '))
      .filter((names) => names.includes(control));
    expect(classes.length).toBeGreaterThan(0);
    for (const names of classes) expect(names).toContain('touch-target');
  });
});

describe('feed card icons', () => {
  const page = readFileSync(resolve(SRC, 'routes/feeds/+page.svelte'), 'utf8');
  const styles = stripComments(styleBlocks('+page.svelte', page).join('\n'));
  const coarse = blockAfter(styles, '@media (pointer: coarse)') ?? '';

  it('gives every icon the same cell on touch, as wide as its target', () => {
    const cell = blockAfter(coarse, '.feed-grid :global(.card-icon)') ?? '';
    expect(cell).toContain('width: calc(var(--icon-sm) + var(--space-3));');
    expect(cell).toContain('--touch-target-w: 100%;');
    expect(cell).toContain('--touch-target-h: var(--touch-comfort);');
    expect(blockAfter(coarse, '.feed-grid :global(.meta-end)')).toMatch(/gap:\s*0;/);
  });

  it('gives no single icon a box of its own on touch', () => {
    const boxed = rules(coarse)
      .filter(({ selector }) => /star-btn|expand-btn|seen-mark|repeat-note/.test(selector))
      .filter(({ body }) => /(?:padding|margin|width|height|--touch-target)/.test(body));
    expect(boxed).toEqual([]);
  });

  it('marks every icon in the card footer as one', () => {
    const card = readFileSync(resolve(SRC, 'lib/components/FeedCard.svelte'), 'utf8');
    const classes = [...card.matchAll(/class="([^"]+)"/g)].map((m) => m[1].split(' '));
    for (const icon of ['repeat-note', 'seen-mark', 'star-btn', 'expand-btn']) {
      const found = classes.filter((names) => names.includes(icon));
      expect(found, icon).toHaveLength(1);
      expect(found[0], icon).toContain('card-icon');
    }
  });

  it('colours the star on hover only where a pointer can hover', () => {
    const hover = blockAfter(styles, '@media (hover: hover)') ?? '';
    expect(hover).toContain('.feed-grid :global(.star-btn:hover)');
    expect(styles.split('.star-btn:hover').length).toBe(2);
  });
});

describe('compact control touch targets', () => {
  it.each([
    ['lib/components/chat/Composer.svelte', 'attach-chip'],
    ['routes/health/documents/+page.svelte', 'link-chip'],
  ])("draws %s %s as minot's removable Chip, which carries the target", (file, chip) => {
    const source = readFileSync(resolve(SRC, file), 'utf8');
    expect(source).toMatch(new RegExp(`<Chip\\s+size="xs"\\s+removable\\s+class="${chip} `));
  });

  it('asks IconButton for the shared target on the Remove of a marker', () => {
    const source = readFileSync(resolve(SRC, 'lib/components/health/MarkerEditor.svelte'), 'utf8');
    expect(source).toMatch(/<IconButton\s+touchTarget/);
  });
});
