// Part of `npm run build`: every page of `build/` runs under its own policy.

import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { policyProblems } from '../csp.js';

const build = join(import.meta.dirname, '..', 'build');
const pages = readdirSync(build, { recursive: true, encoding: 'utf8' }).filter((name) =>
  name.endsWith('.html'),
);

let failed = pages.length === 0;
if (failed) console.error(`no pages in ${build}`);
for (const page of pages) {
  for (const problem of policyProblems(readFileSync(join(build, page), 'utf8'))) {
    failed = true;
    console.error(`${page}: ${problem}`);
  }
}
if (failed) process.exit(1);
console.log(`script policy: ${pages.length} pages checked`);
