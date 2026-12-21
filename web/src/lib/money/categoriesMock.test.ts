import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import type { Category, MonarchProfile, Tag, TransactionRule } from './api';
import { ACTION_TYPES, AMOUNT_OPS, FIELDS } from './rules';
import { mockApi } from '../../../vite-mock-api';

// The Categories and Transactions sections are worked on in the browser
// against this mock, so its refusals have to be the server's: a 400 naming the
// field, a 409 for a category or tag a rule uses.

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
});

it('renames a tag a rule uses, and the rules follow', async () => {
  const tags: Tag[] = (await request('GET', '/tags')).body.tags;
  const business = tags.find((t) => t.name === 'business')!;
  const renamed = await request('PUT', `/tags/${business.id}`, { name: 'work' });
  expect(renamed.status).toBe(200);
  expect(renamed.body.tag.rule_count).toBe(business.rule_count);
  // Put it back: later tests read the shipped tag.
  expect((await request('PUT', `/tags/${business.id}`, { name: 'business' })).status).toBe(200);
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

it('serves about 20 rules that cover every condition field and action type', async () => {
  const rules: TransactionRule[] = (await request('GET', '/transaction-rules')).body.rules;
  expect(rules.length).toBeGreaterThanOrEqual(20);
  const fields = new Set(rules.flatMap((r) => r.conditions.map((c) => c.field)));
  expect([...fields].sort()).toEqual([...FIELDS].sort());
  const amountOps = new Set(
    rules.flatMap((r) => r.conditions.filter((c) => c.field === 'amount').map((c) => c.op)),
  );
  expect([...amountOps].sort()).toEqual([...AMOUNT_OPS].sort());
  const actions = new Set(rules.flatMap((r) => r.actions.map((a) => a.type)));
  expect([...actions].sort()).toEqual([...ACTION_TYPES].sort());
  const order = rules.map((r) => [r.priority, r.id]);
  expect(order).toEqual([...order].sort((a, b) => a[0] - b[0] || a[1] - b[1]));
});

it('counts a category and a tag from the rules that use them', async () => {
  const rules: TransactionRule[] = (await request('GET', '/transaction-rules')).body.rules;
  const categories: Category[] = (await request('GET', '/categories')).body.categories;
  const software = categories.find((c) => c.name === 'Software')!;
  const naming = rules.filter((r) =>
    r.actions.some((a) => a.type === 'category' && a.category_id === software.id),
  );
  expect(software.rule_count).toBe(naming.length);
  expect(software.rule_count).toBeGreaterThan(0);

  const created = await request('POST', '/transaction-rules', {
    source: '',
    conditions: [{ field: 'payee', op: 'iexact', value: 'Lantern Books' }],
    actions: [{ type: 'tags', add: ['Reading'] }],
  });
  expect(created.status).toBe(200);
  const tags: Tag[] = (await request('GET', '/tags')).body.tags;
  expect(tags.find((t) => t.name === 'reading')?.rule_count).toBe(1);
  const removed = await request('DELETE', `/transaction-rules/${created.body.rule.id}`);
  expect(removed.body.removed).toBe(true);
});

it('refuses a rule by the field path the server names', async () => {
  const between = await request('POST', '/transaction-rules', {
    source: '',
    conditions: [
      { field: 'description', op: 'contains', value: 'X' },
      { field: 'amount', op: 'between', value: { min: '20', max: '10' } },
    ],
    actions: [{ type: 'rename', payee: 'X' }],
  });
  expect(between.status).toBe(400);
  expect(between.body.field).toBe('conditions[1].value');

  const noSource = await request('POST', '/transaction-rules', {
    conditions: [{ field: 'payee', op: 'iexact', value: 'X' }],
    actions: [{ type: 'rename', payee: 'X' }],
  });
  expect(noSource.body.field).toBe('source');

  const duplicate = await request('POST', '/transaction-rules', {
    source: '',
    conditions: [{ field: 'description', op: 'contains', value: 'GITHUB' }],
    actions: [{ type: 'notes', notes: 'n' }],
  });
  expect(duplicate.status).toBe(400);
  expect(duplicate.body.field).toBe('conditions');
});

it('previews conditions over synced rows and tests a transaction with a trace', async () => {
  const preview = await request('POST', '/transaction-rules/preview', {
    source: '',
    conditions: [{ field: 'description', op: 'contains', value: 'GITHUB' }],
  });
  expect(preview.body.matched).toBe(3);
  expect(preview.body.scanned).toBeGreaterThanOrEqual(20);
  expect(preview.body.examples).toHaveLength(3);

  const test = await request('POST', '/transaction-rules/test', {
    ledger: 'business',
    source: 'monarch-api',
    description: 'GITHUB INC',
    amount: '-21',
  });
  expect(test.body.classification.payee).toBe('GitHub');
  expect(test.body.classification.category_label).toBe('Business › Software');
  expect(test.body.classification.tags).toEqual(['business']);
  expect(test.body.booking.posting).toBe('Expenses:Software');
  expect(test.body.trace.length).toBeGreaterThan(0);
});

it('stores a split rule, refuses one as a hint, and shows each ledger its share', async () => {
  const body = {
    source: '',
    conditions: [{ field: 'description', op: 'contains', value: 'LANTERN MOBILE' }],
    actions: [{ type: 'split', parts: [{ percent: '50', tags: ['Business'] }, { rest: true }] }],
  };
  const hinted = await request('POST', '/transaction-rules', { ...body, hint: true });
  expect(hinted.status).toBe(400);
  expect(hinted.body.field).toBe('hint');
  const badShare = await request('POST', '/transaction-rules', {
    ...body,
    actions: [{ type: 'split', parts: [{ percent: '120' }, { rest: true }] }],
  });
  expect(badShare.body.field).toBe('actions[0].parts[0].percent');

  const created = await request('POST', '/transaction-rules', body);
  expect(created.status).toBe(200);
  expect(created.body.rule.actions).toEqual([
    { type: 'split', parts: [{ percent: '50', tags: ['business'] }, { rest: true }] },
  ]);

  const test = await request('POST', '/transaction-rules/test', {
    ledger: 'main',
    source: 'monarch-api',
    description: 'LANTERN MOBILE',
  });
  expect(test.body.classification.splits).toHaveLength(2);
  expect(test.body.shares.amount_assumed).toBe(true);
  const business = test.body.shares.ledgers.find((l: any) => l.ledger === 'business');
  expect(business.amount).toBe('50.00');
  const main = test.body.shares.ledgers.find((l: any) => l.ledger === 'main');
  expect(main.amount).toBe('100.00');

  expect((await request('DELETE', `/transaction-rules/${created.body.rule.id}`)).body.removed).toBe(
    true,
  );
});

it('serves the Monarch profiles and writes only what it is given', async () => {
  const profiles: MonarchProfile[] = (await request('GET', '/monarch/profiles')).body.profiles;
  expect(profiles.map((p) => p.name)).toEqual(['business', 'household']);
  const refused = await request('PUT', '/monarch/profiles/household', {
    default_account: 'nope',
  });
  expect(refused.body.field).toBe('default_account');
  await request('PUT', '/monarch/profiles/household', { lookback_days: 14 });
  const after: MonarchProfile[] = (await request('GET', '/monarch/profiles')).body.profiles;
  expect(after.find((p) => p.name === 'household')).toMatchObject({
    lookback_days: 14,
    ledger: 'main',
  });
  const filters = await request('GET', '/monarch/tag-filters?profile=business');
  expect(filters.body.tags).toEqual({ include: ['business'], exclude: ['personal'] });
});
