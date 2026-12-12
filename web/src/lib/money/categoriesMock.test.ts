import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import type { Category, Tag } from './api';
import { mockApi } from '../../../vite-mock-api';

// The Categories section is worked on in the browser against this mock, so its
// refusals have to be the server's: a 400 naming the field, a 409 for a
// category or tag a rule uses.

function mockServer() {
  let middleware: (req: IncomingMessage, res: ServerResponse, next: () => void) => void;
  const configure = mockApi().configureServer as (server: ViteDevServer) => void;
  configure({
    middlewares: {
      use: (handler: typeof middleware) => {
        middleware = handler;
      },
    },
  } as ViteDevServer);
  return function request(method: string, path: string, body?: unknown) {
    return new Promise<{ status: number; body: any }>((resolve) => {
      const req = Readable.from(body ? [Buffer.from(JSON.stringify(body))] : []) as IncomingMessage;
      req.method = method;
      req.url = `/istota/api/money/config${path}`;
      const res = {
        statusCode: 200,
        setHeader() {},
        end(raw: string) {
          resolve({ status: res.statusCode, body: JSON.parse(raw) });
        },
      } as unknown as ServerResponse;
      middleware(req, res, () => resolve({ status: 404, body: null }));
    });
  };
}

const request = mockServer();

it('serves 30 categories in 8 groups and 5 tags', async () => {
  const categories: Category[] = (await request('GET', '/categories')).body.categories;
  expect(categories).toHaveLength(30);
  expect(new Set(categories.filter((c) => c.group_name).map((c) => c.group_name)).size).toBe(8);
  expect(categories.find((c) => c.name === 'Software')?.label).toBe('Business › Software');
  const tags: Tag[] = (await request('GET', '/tags')).body.tags;
  expect(tags).toHaveLength(5);
});

it('refuses a duplicate name and a bad ledger account by field', async () => {
  const dup = await request('POST', '/categories', {
    name: 'software',
    group_name: 'business',
    kind: 'expense',
    account: 'Expenses:Elsewhere',
  });
  expect(dup.status).toBe(400);
  expect(dup.body.field).toBe('name');

  const bad = await request('PUT', '/categories/1', { ledger_accounts: { Business: 'nope' } });
  expect(bad.status).toBe(400);
  expect(bad.body.field).toBe('ledger_accounts.business');
});

it('refuses to delete a category or tag a rule uses', async () => {
  const categories: Category[] = (await request('GET', '/categories')).body.categories;
  const used = categories.find((c) => c.rule_count > 0)!;
  const refused = await request('DELETE', `/categories/${used.id}`);
  expect(refused.status).toBe(409);
  expect(refused.body.rule_ids).toHaveLength(used.rule_count);

  const tags: Tag[] = (await request('GET', '/tags')).body.tags;
  const business = tags.find((t) => t.name === 'business')!;
  expect((await request('DELETE', `/tags/${business.id}`)).status).toBe(409);
  expect((await request('PUT', `/tags/${business.id}`, { name: 'work' })).status).toBe(409);
});

it('imports an account and skips one a category already books to', async () => {
  const resp = await request('POST', '/categories/import-accounts', {
    ledger: 'main',
    accounts: ['Expenses:Pets:Vet', 'Expenses:Business:Software'],
  });
  expect(resp.status).toBe(200);
  expect(resp.body.created.map((c: Category) => c.label)).toEqual(['Pets › Vet']);
  expect(resp.body.skipped).toEqual([
    expect.objectContaining({ account: 'Expenses:Business:Software', reason: 'used' }),
  ]);
});
