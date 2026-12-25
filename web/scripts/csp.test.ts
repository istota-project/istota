import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { directives, inlineScripts, policyProblems, scriptHash } from '../csp.js';
import { playerUrl } from '../src/lib/feeds/embed';

function page(body: string, scripts: string): string {
  return `<html><head><meta http-equiv="content-security-policy" content="script-src ${scripts}"></head><body>${body}</body></html>`;
}

describe('the script policy', () => {
  it('names the inline script of the page template', () => {
    const inline = inlineScripts(readFileSync('src/app.html', 'utf8'));
    expect(inline).toHaveLength(1);
    expect(directives['script-src']).toEqual(['self', scriptHash(inline[0])]);
  });

  it('lets each feed player in', () => {
    for (const url of ['https://youtu.be/abcdefghijk', 'https://vimeo.com/123456789']) {
      expect(directives['frame-src']).toContain(new URL(playerUrl(url)!).origin);
    }
  });

  it("lets MapLibre's blob worker and the srcdoc previews in, and leaves the open lists out", () => {
    expect(directives['worker-src']).toContain('blob:');
    expect(directives['frame-src']).toContain('about:');
    for (const name of [
      'default-src',
      'img-src',
      'media-src',
      'connect-src',
      'base-uri',
    ] as const) {
      expect(directives[name]).toBeUndefined();
    }
  });
});

describe('policyProblems', () => {
  const body = 'start()';

  it('passes a page whose scripts are all named', () => {
    const html = page(
      `<script>${body}</script><script src="a.js"></script>`,
      `'${scriptHash(body)}'`,
    );
    expect(policyProblems(html)).toEqual([]);
  });

  it('reports a script the policy does not name', () => {
    expect(policyProblems(page(`<script>${body}</script>`, "'self'"))).toHaveLength(1);
  });

  it('reports a script from another origin', () => {
    for (const src of ['https://cdn.example.test/x.js', '//cdn.example.test/x.js']) {
      expect(policyProblems(page(`<script src="${src}"></script>`, "'self'"))).toHaveLength(1);
    }
  });

  it('reports an inline handler, but not one in a comment', () => {
    expect(policyProblems(page('<img src="x" onload="a()">', "'self'"))).toHaveLength(1);
    expect(policyProblems(page('<!-- <img onload="a()"> -->', "'self'"))).toEqual([]);
  });

  it('reports a page with no policy, and one that allows any inline script', () => {
    expect(policyProblems('<html></html>')).toEqual(['no policy']);
    expect(policyProblems(page('', "'unsafe-inline'"))).toHaveLength(1);
  });
});
