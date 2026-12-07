/**
 * The mock backend's profile carries the three keys the Text messages card reads,
 * in the shape `GET /settings/profile` sends (`webui.app._weak_turn_options`).
 * The default and refused sets are read off the Python source, so a mock that
 * offers a refused scope, or calls a default a choice, fails here.
 */
import { expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { mockApi } from '../../../vite-mock-api';

const SRC = resolve(__dirname, '../../../../src/istota');

function pythonNames(file: string, pattern: RegExp): string[] {
  const match = readFileSync(resolve(SRC, file), 'utf-8').match(pattern);
  if (!match) throw new Error(`${pattern} not found in ${file}`);
  return [...match[1].matchAll(/"([a-z_]+)"/g)].map((m) => m[1]);
}

const DEFAULTS = pythonNames(
  'rooms/scopes.py',
  /WEAK_TURN_DEFAULT_SCOPES = frozenset\(\s*\{([^}]*)\}/,
);
const REFUSED = pythonNames('user_profiles.py', /WEAK_TURN_REFUSED_SCOPES = \(([^)]*)\)/);
const MAIL_REFUSED = pythonNames('user_profiles.py', /CORRESPONDENT_REFUSED_SCOPES = \(([^)]*)\)/);

function middlewareOf() {
  let middleware!: (req: IncomingMessage, res: ServerResponse, next: () => void) => void;
  const configure = mockApi().configureServer as (server: ViteDevServer) => void;
  configure({
    middlewares: {
      use: (handler: typeof middleware) => {
        middleware = handler;
      },
    },
  } as ViteDevServer);
  return (method: string, body?: unknown, path = '/settings/profile') =>
    new Promise<{ status: number; body: any }>((done) => {
      const req = Readable.from(body ? [Buffer.from(JSON.stringify(body))] : []) as IncomingMessage;
      req.method = method;
      req.url = `/istota/api${path}`;
      const res = {
        statusCode: 200,
        setHeader() {},
        end(raw: string) {
          done({ status: res.statusCode, body: JSON.parse(raw) });
        },
      } as unknown as ServerResponse;
      middleware(req, res, () => done({ status: 404, body: null }));
    });
}

function expectRealOptions(options: { defaults: string[]; choices: string[] }) {
  expect(Object.keys(options).sort()).toEqual(['choices', 'defaults']);
  const { defaults, choices } = options;
  // The backend lists both in skill-index order: sorted.
  expect(defaults).toEqual([...defaults].sort());
  expect(choices).toEqual([...choices].sort());
  expect(defaults.length).toBeGreaterThan(0);
  expect(defaults.every((name) => DEFAULTS.includes(name))).toBe(true);
  expect(choices.length).toBeGreaterThanOrEqual(2);
  expect(choices.filter((name) => DEFAULTS.includes(name) || REFUSED.includes(name))).toEqual([]);
}

it('read the default and refused sets off the Python source', () => {
  expect(DEFAULTS).toContain('calendar');
  expect(REFUSED).toContain('files');
  expect(MAIL_REFUSED).toContain('developer');
});

it('serves a bound number and the SMS options in the real shape', async () => {
  const request = middlewareOf();
  const { status, body } = await request('GET');
  expect(status).toBe(200);
  const profile = body.profile;
  expect(profile.sms_number_bound).toBe(true);
  expect(profile.weak_turn_scopes).toEqual([]);
  expectRealOptions(profile.weak_turn_options);
});

it('gives the admin editor the same options, and offers mail nothing refused', async () => {
  const request = middlewareOf();
  const { status, body } = await request('GET', undefined, '/admin/users/bob');
  expect(status).toBe(200);
  expect(body.profile.weak_turn_scopes).toEqual([]);
  expectRealOptions(body.options.weak_turn_options);
  expect(
    body.options.correspondent_scopes.filter((name: string) => MAIL_REFUSED.includes(name)),
  ).toEqual([]);
});

it('keeps a widened scope across a save', async () => {
  const request = middlewareOf();
  const { body } = await request('GET');
  const pick = body.profile.weak_turn_options.choices[0];
  expect((await request('PUT', { weak_turn_scopes: [pick] })).status).toBe(200);
  expect((await request('GET')).body.profile.weak_turn_scopes).toEqual([pick]);
  await request('PUT', { weak_turn_scopes: [] });
});
