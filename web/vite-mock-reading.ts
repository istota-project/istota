import { execFile } from 'node:child_process';
import { readFileSync } from 'node:fs';
import type { ServerResponse } from 'node:http';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import type { Plugin } from 'vite';

/**
 * The reading components on the mock dev server: a page that shows them
 * (`src/reading-preview/`, at `/istota/mock/reading/`) and what it loads. The
 * bodies and the document with its content policy come from `istota.reading`
 * itself, so what is looked at is what the server would send. That takes the
 * checkout's Python environment (`uv sync --extra test`).
 */
const PAGE = '/istota/mock/reading/';
const API = '/istota/api/mock/reading/';
const HERE = dirname(fileURLToPath(import.meta.url));
const PREVIEW = resolve(HERE, 'src/reading-preview');

const PYTHON = `
import json, sys
from dataclasses import asdict
from istota.reading.original import original_csp, original_document
from istota.reading.profiles import LETTER
from istota.reading.render import Body, Options, render

asked = json.load(sys.stdin)

def image_url(address):
    if not asked["pictures"]:
        return None
    return asked["picture"] + address.replace("https://pictures.example.com/", "")

if asked["what"] == "original":
    page = asdict(original_document(asked["html"], image_url=image_url))
    page["csp"] = original_csp(asked["origin"] + asked["picture"])
else:
    page = asdict(render(
        Body(html=asked["html"], plain=None),
        Options(LETTER, view=asked["view"], image_url=image_url),
    ))
json.dump(page, sys.stdout)
`;

function ask(question: Record<string, unknown>): Promise<Record<string, any>> {
  return new Promise((done, failed) => {
    const child = execFile(
      'uv',
      ['run', '--no-sync', 'python', '-c', PYTHON],
      { cwd: resolve(HERE, '..'), encoding: 'utf8', maxBuffer: 8 * 1024 * 1024 },
      (error, stdout) => (error ? failed(error) : done(JSON.parse(stdout))),
    );
    child.stdin?.end(JSON.stringify(question));
  });
}

/** A picture of the size its address names, a second and a half late for the
 *  one that is to be seen arriving. */
function sendPicture(url: URL, res: ServerResponse) {
  const [width, height] = (url.searchParams.get('size') ?? '320x180').split('x').map(Number);
  res.setHeader('Content-Type', 'image/svg+xml');
  const svg =
    `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}">` +
    '<rect width="100%" height="100%" fill="#7ba7bc"/>' +
    '<rect y="60%" width="100%" height="40%" fill="#2f5d73"/></svg>';
  setTimeout(() => res.end(svg), url.pathname.endsWith('/slow') ? 1500 : 0);
}

export function mockReading(): Plugin {
  return {
    name: 'istota-mock-reading',
    configureServer(server) {
      server.middlewares.use(async (req, res, next) => {
        const url = new URL(req.url ?? '/', `http://${req.headers.host ?? 'localhost'}`);
        const read = (name: string) => readFileSync(resolve(PREVIEW, name), 'utf8');
        try {
          if (url.pathname === PAGE) {
            res.setHeader('Content-Type', 'text/html; charset=utf-8');
            res.end(await server.transformIndexHtml(req.url!, read('index.html')));
            return;
          }
          if (!url.pathname.startsWith(API)) return next();

          const what = url.pathname.slice(API.length);
          const question = {
            what,
            pictures: url.searchParams.get('pictures') !== '0',
            picture: `${API}picture/`,
            origin: url.origin,
          };
          if (what.startsWith('picture/')) {
            sendPicture(url, res);
          } else if (what === 'original') {
            const page = await ask({ ...question, html: read('newsletter.html') });
            res.setHeader('Content-Type', 'text/html; charset=utf-8');
            res.setHeader('Content-Security-Policy', page.csp);
            res.setHeader('X-Content-Type-Options', 'nosniff');
            res.end(page.html);
          } else {
            const view = url.searchParams.get('view') === 'text' ? 'text' : 'clean';
            res.setHeader('Content-Type', 'application/json');
            res.end(JSON.stringify(await ask({ ...question, view, html: read('letter.html') })));
          }
        } catch (error) {
          res.statusCode = 500;
          res.end(String(error));
        }
      });
    },
  };
}
