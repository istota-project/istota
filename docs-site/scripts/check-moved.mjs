// Whether every section the docs site has published still resolves.
//
//   node scripts/check-moved.mjs              check build/ against published-urls.json
//   node scripts/check-moved.mjs --record     add what build/ has to published-urls.json
//   ... --site DIR                            use DIR instead of docs-site/
//
// It reads the built HTML because the real heading ids are only there. Pages
// are checked from the sources by tests/test_docs_structure.py; this checks
// sections, and runs after every `npm run build` as `postbuild`.
//
// published-urls.json only grows. --record is its one writer, and leaves the
// file's digest beside it in published-urls.sha256, so an entry taken out by
// hand is reported here and by the test suite with no git history to compare.
import {createHash} from 'node:crypto';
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
const digestFile = path.join(site, 'published-urls.sha256');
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

function digest(text) {
  return createHash('sha256').update(text).digest('hex');
}

/** Why published-urls.json is not as --record left it, or null when it is. */
function publishedProblem() {
  if (!existsSync(publishedFile) || !existsSync(digestFile)) {
    return 'published-urls.json or published-urls.sha256 is missing: restore both from git';
  }
  if (digest(readFileSync(publishedFile)) !== readFileSync(digestFile, 'utf8').trim()) {
    return 'published-urls.json was changed by hand: restore it and published-urls.sha256 from git, then run --record';
  }
  return null;
}

/** The pages and sections in the build that `published` does not have, as [url, section]. */
function unrecorded(pages, published) {
  const missing = [];
  for (const [url, page] of pages) {
    if (page.isRedirect) continue;
    if (!published[url]) missing.push([url, null]);
    for (const section of page.sections) {
      if (!published[url]?.includes(section)) missing.push([url, section]);
    }
  }
  return missing;
}

function record(pages, published) {
  for (const [url, section] of unrecorded(pages, published)) {
    published[url] ??= [];
    if (section !== null) published[url].push(section);
  }
  const sorted = Object.fromEntries(Object.keys(published).sort().map((url) => [url, published[url]]));
  const text = `${JSON.stringify(sorted, null, 2)}\n`;
  writeFileSync(publishedFile, text);
  writeFileSync(digestFile, `${digest(text)}\n`);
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
      // An entry naming that very section says the two are the same one.
      const [targetPage, targetHash] = target.split('#');
      const isLanding = withSlash(targetPage) === withSlash(to) && targetHash === anchor;
      if (!isLanding && pages.get(withSlash(to))?.ids.has(anchor)) {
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
  for (const [url, section] of unrecorded(pages, published)) {
    const address = section === null ? url : `${url}#${section}`;
    problems.push(`${address} is not in published-urls.json: run node docs-site/scripts/check-moved.mjs --record`);
  }
  return problems;
}

const pages = existsSync(buildDir) ? readBuild() : new Map();
const damaged = publishedProblem();
let problems = [];
if (pages.size === 0) {
  problems = [`no built pages under ${buildDir}`];
} else if (damaged) {
  problems = [damaged];
} else {
  const published = JSON.parse(readFileSync(publishedFile, 'utf8'));
  if (args.includes('--record')) {
    record(pages, published);
  } else {
    problems = check(pages, published, JSON.parse(readFileSync(movedFile, 'utf8')));
  }
}

for (const problem of problems) console.error(`check-moved: ${problem}`);
if (problems.length > 0) process.exit(1);
