// The script policy of every built page. SvelteKit writes it into each page as
// a <meta>, with the hash of that page's own inline script added, so the copy
// the service worker keeps carries it too. `frame-ancestors` does nothing in a
// <meta> and is a response header (`src/istota/webui/response_headers.py`).

import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

/** @param {string} source @returns {`sha256-${string}`} */
export function scriptHash(source) {
  return `sha256-${createHash('sha256').update(source).digest('base64')}`;
}

/** The body of every inline script in a page. @param {string} html @returns {string[]} */
export function inlineScripts(html) {
  return [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)]
    .filter(([, attributes]) => !/\ssrc\s*=/i.test(attributes))
    .map(([, , body]) => body);
}

const template = readFileSync(join(import.meta.dirname, 'src', 'app.html'), 'utf8');

// Only what limits a script. There is no default-src, img-src, media-src or
// connect-src: feeds show pictures and sound from any host, and a map style
// names hosts of its own, so those lists would allow everything. style-src
// would need 'unsafe-inline'. base-uri is left out because the HTML preview is
// a srcdoc page, which inherits this policy and sets its own base.
/** @type {import('@sveltejs/kit').CspDirectives} */
export const directives = {
  // Kit hashes the script it writes itself, not the one in the template.
  'script-src': ['self', ...inlineScripts(template).map(scriptHash)],
  // blob: is MapLibre's worker; PDF.js and the service worker are files.
  'worker-src': ['self', 'blob:'],
  // A lab report's PDF is an <embed>, which some browsers check as a frame.
  'object-src': ['self'],
  // The players `playerUrl` in src/lib/feeds/embed.ts builds. `about:` is the
  // srcdoc previews, in case a browser checks those here.
  'frame-src': [
    'self',
    /** @type {any} */ ('about:'),
    'https://www.youtube-nocookie.com',
    'https://player.vimeo.com',
  ],
  'form-action': ['self'],
};

/**
 * The scripts in a page that its own policy would refuse, one line each.
 * @param {string} html
 * @returns {string[]}
 */
export function policyProblems(html) {
  const policy = html.match(/<meta http-equiv="content-security-policy" content="([^"]*)"/i)?.[1];
  if (!policy) return ['no policy'];
  const scripts = policy
    .split(';')
    .map((directive) => directive.trim().split(/\s+/))
    .find(([name]) => name === 'script-src');
  if (!scripts) return ['no script-src'];

  const problems = [];
  for (const source of ["'unsafe-inline'", "'unsafe-eval'"]) {
    if (scripts.includes(source)) problems.push(`script-src has ${source}`);
  }
  for (const body of inlineScripts(html)) {
    if (!scripts.includes(`'${scriptHash(body)}'`)) {
      problems.push(`inline script not in the policy: ${body.trim().slice(0, 60)}`);
    }
  }
  for (const [, source] of html.matchAll(/<script\b[^>]*\ssrc\s*=\s*["']?([^"'\s>]*)/gi)) {
    if (/^([a-z][a-z0-9+.-]*:|\/\/)/i.test(source)) {
      problems.push(`script from another origin: ${source}`);
    }
  }
  const markup = html.replace(/<script\b[\s\S]*?<\/script>/gi, '').replace(/<!--[\s\S]*?-->/g, '');
  for (const [tag] of markup.matchAll(/<[a-z][^>]*\son[a-z]+\s*=[^>]*>/gi)) {
    problems.push(`inline event handler: ${tag.slice(0, 60)}`);
  }
  return problems;
}
