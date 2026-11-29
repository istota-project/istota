import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import type { PlacesResponse } from '$lib/api';
import { mockApi } from '../../../vite-mock-api';

function server() {
  let middleware: (req: IncomingMessage, res: ServerResponse, next: () => void) => void;
  const configure = mockApi().configureServer as (server: ViteDevServer) => void;
  configure({
    middlewares: {
      use: (handler: typeof middleware) => {
        middleware = handler;
      },
    },
  } as ViteDevServer);
  return (path: string) =>
    new Promise<PlacesResponse>((resolve, reject) => {
      const req = Readable.from([]) as IncomingMessage;
      req.method = 'GET';
      req.url = `/istota/api${path}`;
      const res = {
        statusCode: 200,
        setHeader() {},
        end(raw: string) {
          resolve(JSON.parse(raw));
        },
      } as unknown as ServerResponse;
      middleware(req, res, () => reject(new Error(`unmocked ${path}`)));
    });
}

it('serves places the way the real route does, with and without near=last', async () => {
  const get = server();

  const plain = await get('/location/places');
  expect('anchor' in plain).toBe(false);
  expect(plain.places.every((p) => typeof p.visit_count === 'number')).toBe(true);
  expect(plain.places.some((p) => p.distance_m !== undefined)).toBe(false);

  const near = await get('/location/places?near=last');
  expect(near.anchor?.source).toBe('last_fix');
  const distances = near.places.map((p) => p.distance_m as number);
  expect(distances).toEqual([...distances].sort((a, b) => a - b));
  // Enough on each side of the radius, visited and not, for every sidebar state.
  expect(near.places.filter((p) => p.distance_m! <= 50_000).length).toBeGreaterThan(2);
  expect(near.places.filter((p) => p.distance_m! > 50_000).length).toBeGreaterThan(1);
  expect(near.places.some((p) => p.visit_count === 0)).toBe(true);
  expect(near.places.some((p) => p.visit_count > 0)).toBe(true);

  const within = await get('/location/places?near=last&within_km=50');
  expect(within.places.length).toBeLessThan(near.places.length);
  expect(within.places.every((p) => p.distance_m! <= 50_000)).toBe(true);
});
