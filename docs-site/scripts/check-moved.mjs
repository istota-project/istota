// Whether every section the docs site had before the restructure still resolves.
//
//   node scripts/check-moved.mjs              check build/ against published-urls.json
//   node scripts/check-moved.mjs --record     write published-urls.json from build/
//   ... --site DIR                            use DIR instead of docs-site/
//
// It reads the built HTML because the real heading ids are only there. Pages
// are checked from the sources by tests/test_docs_structure.py; this checks
// sections, and runs after every `npm run build` as `postbuild`.
import {existsSync, readFileSync, readdirSync, writeFileSync} from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

const args = process.argv.slice(2);
const siteFlag = args.indexOf('--site');
const site =
  siteFlag === -1
    ? path.dirname(path.dirname(fileURLToPath(import.meta.url)))
    : path.resolve(args[siteFlag + 1]);
const buildDir = path.join(site, 'build');
const publishedFile = path.join(site, 'published-urls.json');
const movedFile = path.join(site, 'moved-pages.json');

function withSlash(url) {
  return url.endsWith('/') ? url : `${url}/`;
}

/** Every built page by its URL under the site's base, `/features/email/`. */
function readBuild() {
  const pages = new Map();
  for (const file of readdirSync(buildDir, {recursive: true})) {
    if (path.basename(file) !== 'index.html') continue;
    const dir = path.dirname(file).split(path.sep).join('/');
    const url = dir === '.' ? '/' : `/${dir}/`;
    const html = readFileSync(path.join(buildDir, file), 'utf8');
    pages.set(url, {
      // The redirect plugin writes these; the reader never stays on one.
      isRedirect: /<meta http-equiv="refresh"/.test(html),
      ids: new Set([...html.matchAll(/\sid="([^"]+)"/g)].map((m) => m[1])),
      sections: [...html.matchAll(/<h2[^>]*\sid="([^"]+)"/g)].map((m) => m[1]),
    });
  }
  return pages;
}

function record(pages) {
  if (existsSync(publishedFile)) {
    return [`${publishedFile} exists. It is the baseline from before the restructure and is not written again.`];
  }
  const published = {};
  for (const url of [...pages.keys()].sort()) {
    published[url] = pages.get(url).sections;
  }
  writeFileSync(publishedFile, `${JSON.stringify(published, null, 2)}\n`);
  return [];
}

/** Why `/page#hash` does not resolve in this build, or null when it does. */
function targetProblem(pages, target) {
  const [page, hash] = target.split('#');
  const built = pages.get(withSlash(page));
  if (!built || built.isRedirect) return `${target}: no such page`;
  if (hash !== undefined && !built.ids.has(hash)) return `${target}: no such section on that page`;
  return null;
}

function check(pages, published, moved) {
  const problems = [];
  const entries = new Map(moved.map((entry) => [withSlash(entry.from), entry]));
  const sentTo = new Map(); // Keyed as movedAnchors.ts keys it.

  for (const {from, to, anchors = {}} of moved) {
    const pageProblem = targetProblem(pages, to);
    if (pageProblem) problems.push(`${from} moves to ${pageProblem}`);
    for (const [anchor, target] of Object.entries(anchors)) {
      const problem = targetProblem(pages, target);
      if (problem) problems.push(`${from}#${anchor} is sent to ${problem}`);
      const landing = `${withSlash(to)}#${anchor}`;
      const other = sentTo.get(landing);
      if (other !== undefined && other !== target) {
        problems.push(`${landing} is sent to both ${other} and ${target}, and only the last would apply`);
      }
      sentTo.set(landing, target);
      // movedAnchors.ts leaves a hash alone when the page has it, so this
      // entry would never apply and the reader would land on the other section.
      if (pages.get(withSlash(to))?.ids.has(anchor)) {
        problems.push(`${from}#${anchor} has an entry, but ${to} has a section with that id, so the entry is never used`);
      }
    }
  }

  for (const [url, sections] of Object.entries(published)) {
    const entry = entries.get(url);
    const landing = pages.get(withSlash(entry?.to ?? url));
    if (!landing || landing.isRedirect) {
      problems.push(`${url}: the page is gone and moved-pages.json does not say where`);
      continue;
    }
    for (const section of sections) {
      if (landing.ids.has(section) || Object.hasOwn(entry?.anchors ?? {}, section)) continue;
      problems.push(`${url}#${section}: not on ${withSlash(entry?.to ?? url)}, and moved-pages.json does not say where it went`);
    }
  }
  return problems;
}

const pages = existsSync(buildDir) ? readBuild() : new Map();
let problems;
if (pages.size === 0) {
  problems = [`no built pages under ${buildDir}`];
} else if (args.includes('--record')) {
  problems = record(pages);
} else {
  const published = JSON.parse(readFileSync(publishedFile, 'utf8'));
  const moved = JSON.parse(readFileSync(movedFile, 'utf8'));
  problems = check(pages, published, moved);
}

for (const problem of problems) console.error(`check-moved: ${problem}`);
if (problems.length > 0) process.exit(1);
