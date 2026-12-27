// Part of `npm run build`: every page of `build/` sets the Kit global its bundle
// reads. The name is a hash of the version, so the two differ when the version
// changed during the build, and then no page starts.

import { readFileSync, readdirSync } from 'node:fs';
import { join, resolve } from 'node:path';

const GLOBAL = /__sveltekit_[a-z0-9]+/g;

/**
 * @param {string} build the directory `vite build` wrote
 * @returns {string[]}
 */
export function kitGlobalProblems(build) {
  const files = readdirSync(build, { recursive: true, encoding: 'utf8' });
  const namesIn = (/** @type {string[]} */ names) =>
    new Set(names.flatMap((name) => readFileSync(join(build, name), 'utf8').match(GLOBAL) ?? []));

  const bundle = namesIn(files.filter((name) => name.endsWith('.js')));
  if (bundle.size !== 1) {
    return [`the bundle reads ${bundle.size} Kit globals, expected 1: ${[...bundle].join(', ')}`];
  }
  const [expected] = bundle;

  const pages = files.filter((name) => name.endsWith('.html'));
  if (pages.length === 0) return [`no pages in ${build}`];
  const problems = [];
  for (const page of pages) {
    const set = [...namesIn([page])];
    if (set.length !== 1 || set[0] !== expected) {
      problems.push(
        `${page}: sets ${set.join(', ') || 'no Kit global'}, the bundle reads ${expected}`,
      );
    }
  }
  return problems;
}

if (process.argv[1] && resolve(process.argv[1]) === import.meta.filename) {
  const problems = kitGlobalProblems(join(import.meta.dirname, '..', 'build'));
  for (const problem of problems) console.error(problem);
  if (problems.length > 0) process.exit(1);
  console.log('kit global: the pages and the bundle agree');
}
