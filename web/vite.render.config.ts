// The render bundles: each `src/render/<name>/main.ts` built into one
// self-contained `build-render/<name>.html`, which the daemon sends to the
// browser service's `POST /render-document` as a document (see
// `src/render/host.ts`). `build-render/manifest.json` maps each name to the
// sha256 of its file, which the daemon checks before it sends one.
//
// One Vite environment per entry, because inlining a bundle's dynamic imports
// (MapLibre is one) works only on a build with a single input. The output is
// not under `build/`, so the web service never serves it.
//
// The relic viewer (`src/relic-viewer/`) is built here too, and is no renderer:
// it is a page of the app with a content policy of its own, so it needs its own
// files, which `istota/relics/viewer.py` serves from `build-render/relic-viewer/`.
//
//   npm run build:render     (also the second half of `npm run build`)

import { createHash } from 'node:crypto';
import { mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { svelte } from '@sveltejs/vite-plugin-svelte';
import { defineConfig, type Plugin, type Rollup } from 'vite';
import { renderDocument, renderEntries, viewerProblem } from './src/render/build';

const ROOT = import.meta.dirname;
const ENTRIES = resolve(ROOT, 'src/render');
const OUT = resolve(ROOT, 'build-render');
const VIEWER = 'relic_viewer';
const VIEWER_SRC = resolve(ROOT, 'src/relic-viewer');

// Vite environment names allow no hyphen; a renderer name is `[a-z0-9-]`.
function environmentName(name: string): string {
  return `render_${name.replace(/-/g, '_')}`;
}

const names = renderEntries(ENTRIES);
const nameOfEnvironment = new Map(names.map((name) => [environmentName(name), name]));

function singleFile(): Plugin {
  return {
    name: 'istota-render-single-file',
    apply: 'build',
    generateBundle: {
      // Last, after Vite's import analysis has replaced its `__VITE_PRELOAD__`
      // placeholder in its own generateBundle. Run earlier, the placeholder is
      // inlined as an undefined name and every inlined dynamic import rejects.
      order: 'post',
      handler(_options, bundle) {
        const name = nameOfEnvironment.get(this.environment.name);
        if (!name) return;
        const chunks = Object.values(bundle).filter(
          (item): item is Rollup.OutputChunk => item.type === 'chunk',
        );
        if (chunks.length !== 1) {
          this.error(`render bundle ${name} built ${chunks.length} chunks; it must be one`);
        }
        const css = Object.values(bundle)
          .filter(
            (item): item is Rollup.OutputAsset =>
              item.type === 'asset' && item.fileName.endsWith('.css'),
          )
          .map((item) => String(item.source))
          .join('\n');
        for (const key of Object.keys(bundle)) delete bundle[key];
        this.emitFile({
          type: 'asset',
          fileName: `${name}.html`,
          source: renderDocument(name, chunks[0].code, css),
        });
      },
    },
  };
}

/**
 * `$app/*`, which only a SvelteKit build has: `app-<name>.ts` beside the
 * renderers, or beside the viewer, which has the app's base path.
 */
function appModules(): Plugin {
  return {
    name: 'istota-render-app-modules',
    enforce: 'pre',
    resolveId(id) {
      if (!id.startsWith('$app/')) return null;
      const dir = this.environment.name === VIEWER ? VIEWER_SRC : ENTRIES;
      return resolve(dir, `${id.slice(1).replace('/', '-')}.ts`);
    },
  };
}

function checkViewer(): Plugin {
  return {
    name: 'istota-relic-viewer-check',
    apply: 'build',
    generateBundle: {
      order: 'post',
      handler(_options, bundle) {
        if (this.environment.name !== VIEWER) return;
        const js = bundle['viewer.js'];
        const css = bundle['viewer.css'];
        const problem = viewerProblem(
          Object.keys(bundle),
          js?.type === 'chunk' ? js.code : '',
          css?.type === 'asset' ? String(css.source) : '',
        );
        if (problem) this.error(problem);
      },
    },
  };
}

function writeManifest(names: string[]): void {
  const manifest: Record<string, string> = {};
  for (const name of names) {
    const body = readFileSync(join(OUT, `${name}.html`));
    manifest[name] = createHash('sha256').update(body).digest('hex');
  }
  writeFileSync(join(OUT, 'manifest.json'), `${JSON.stringify(manifest, null, 2)}\n`);
}

const ONE_CHUNK = {
  emptyOutDir: false,
  copyPublicDir: false,
  cssCodeSplit: false,
  modulePreload: false as const,
};
const ONE_CHUNK_OUTPUT = { format: 'es' as const, inlineDynamicImports: true };

export default defineConfig({
  plugins: [appModules(), svelte({ hot: false }), singleFile(), checkViewer()],
  publicDir: false,
  define: {
    __APP_VERSION__: JSON.stringify('render'),
    __APP_BUILT_AT__: JSON.stringify(''),
  },
  resolve: {
    alias: {
      $lib: resolve(ROOT, 'src/lib'),
    },
  },
  environments: {
    ...Object.fromEntries(
      names.map((name) => [
        environmentName(name),
        {
          consumer: 'client' as const,
          build: {
            ...ONE_CHUNK,
            outDir: OUT,
            // Everything a bundle imports becomes a data: URI: the document
            // is served alone and fetches nothing from its own origin.
            assetsInlineLimit: Number.MAX_SAFE_INTEGER,
            rollupOptions: { input: join(ENTRIES, name, 'main.ts'), output: ONE_CHUNK_OUTPUT },
          },
        },
      ]),
    ),
    [VIEWER]: {
      consumer: 'client' as const,
      build: {
        ...ONE_CHUNK,
        outDir: join(OUT, 'relic-viewer'),
        rollupOptions: {
          input: join(VIEWER_SRC, 'main.ts'),
          output: {
            ...ONE_CHUNK_OUTPUT,
            entryFileNames: 'viewer.js',
            assetFileNames: 'viewer[extname]',
          },
        },
      },
    },
  },
  builder: {
    async buildApp(builder) {
      rmSync(OUT, { recursive: true, force: true });
      mkdirSync(OUT, { recursive: true });
      for (const name of names) {
        await builder.build(builder.environments[environmentName(name)]);
      }
      writeManifest(names);
      await builder.build(builder.environments[VIEWER]);
    },
  },
});
