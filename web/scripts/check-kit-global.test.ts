import { spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { kitGlobalProblems } from './check-kit-global.mjs';

describe('kitGlobalProblems', () => {
  let build: string;

  beforeEach(() => {
    build = mkdtempSync(join(tmpdir(), 'kit-global-'));
    mkdirSync(join(build, '_app'));
    writeFileSync(join(build, '_app/start.js'), 'if(globalThis.__sveltekit_abc123.data){}');
  });
  afterEach(() => rmSync(build, { recursive: true, force: true }));

  it('passes when the page sets the global the bundle reads', () => {
    writeFileSync(join(build, 'index.html'), '<script>__sveltekit_abc123 = {}</script>');
    expect(kitGlobalProblems(build)).toEqual([]);
  });

  it('reports a page that sets another one, or none', () => {
    writeFileSync(join(build, 'index.html'), '<script>__sveltekit_zzz999 = {}</script>');
    writeFileSync(join(build, 'other.html'), '<p></p>');
    expect(kitGlobalProblems(build)).toHaveLength(2);
  });

  it('reports a build with no pages, and a bundle with no global', () => {
    expect(kitGlobalProblems(build)).toHaveLength(1);
    writeFileSync(join(build, '_app/start.js'), '');
    expect(kitGlobalProblems(build)).toHaveLength(1);
  });
});

// Kit loads the config several times in one build, with a new query each time.
describe('the version in svelte.config.js', () => {
  function versions(sha: string): string[] {
    const script = `
      const load = async (n) => (await import('./svelte.config.js?n=' + n)).default.kit.version.name;
      const first = await load(1);
      await new Promise((done) => setTimeout(done, 20));
      console.log(JSON.stringify([first, await load(2)]));
    `;
    const run = spawnSync(process.execPath, ['--input-type=module', '-e', script], {
      cwd: process.cwd(),
      env: { ...process.env, ISTOTA_BUILD_SHA: sha },
      encoding: 'utf8',
      timeout: 60_000,
    });
    return JSON.parse(run.stdout);
  }

  it('is the same each time the file is evaluated', () => {
    const [first, second] = versions('');
    expect(first).toMatch(/^\d+$/);
    expect(second).toBe(first);
  });

  it('is the stamped commit when there is one', () => {
    expect(versions('abc123')).toEqual(['abc123', 'abc123']);
  });
});
