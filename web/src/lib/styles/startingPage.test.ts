import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { blockAfter, readLayer, stripComments } from './cascade';

// nginx's starting page (`docker/nginx/starting.html`) is served while the web
// service is down, so it can load nothing from the app and copies the colour
// tokens it uses. This holds each copy to the app's own value, in both themes:
// minot's tokens.css as installed, plus app-tokens.css. `--glow` is the page's
// own and has no token. The page's pre-paint script is held to app.html's by
// tests/test_nginx_starting_page.py.

const PAGE_OWN = new Set(['--glow']);

const page = readFileSync(resolve(process.cwd(), '../docker/nginx/starting.html'), 'utf8');
const sheets = [readLayer('tokens'), readLayer('app-tokens')];

function declarations(body: string | null): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [, name, value] of stripComments(body ?? '').matchAll(
    /^\s*(--[\w-]+)\s*:\s*([^;]+);/gm,
  )) {
    out[name] = value.trim();
  }
  return out;
}

function appTokens(selector: string): Record<string, string> {
  return Object.assign({}, ...sheets.map((css) => declarations(blockAfter(css, `${selector} {`))));
}

describe('the starting page’s colour tokens', () => {
  for (const selector of [':root', ":root[data-theme='light']"]) {
    it(`are the app’s in ${selector}`, () => {
      const copied = declarations(blockAfter(page, `${selector} {`));
      const names = Object.keys(copied).filter((name) => !PAGE_OWN.has(name));
      expect(names.length).toBeGreaterThan(0);
      const app = appTokens(selector);
      for (const name of names) {
        expect(copied[name], name).toBe(app[name]);
      }
    });
  }
});
