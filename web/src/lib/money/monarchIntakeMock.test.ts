import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import type { ConversionEntry, LedgerRoutesView, SourceOverlap, SwitchPlan } from './api';
import { mockApi } from '../../../vite-mock-api';

// The Monarch card, the conversion page and the import account controls are
// worked on in the browser against this mock, so it has to walk the whole
// switch: refused until the categories are converted and every Monarch account
// is mapped, then one way. One module instance, so the steps run in order.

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
      const raw = body ? JSON.stringify(body) : '';
      const req = Readable.from(raw ? [Buffer.from(raw)] : []) as IncomingMessage;
      req.method = method;
      req.url = `/istota/api/money${path}`;
      const res = {
        statusCode: 200,
        setHeader() {},
        end(text: string) {
          resolve({ status: res.statusCode, body: JSON.parse(text) });
        },
      } as unknown as ServerResponse;
      middleware(req, res, () => resolve({ status: 404, body: null }));
    });
  };
}

const request = mockServer();
// The local date: the mock's switch, like the page, reckons today in the user's zone.
const now = new Date();
const today = [
  now.getFullYear(),
  String(now.getMonth() + 1).padStart(2, '0'),
  String(now.getDate()).padStart(2, '0'),
].join('-');

it('reports overlapping sources and ends the replaced account on a replacement', async () => {
  const listed = (await request('GET', '/config/import-accounts')).body;
  const overlaps: SourceOverlap[] = listed.overlaps;
  expect(overlaps).toHaveLength(1);
  expect(overlaps[0].account).toBe('Liabilities:Card:Daily');
  expect(overlaps[0].import_accounts.map((s) => s.source).sort()).toEqual([
    'fidelity-fullview-csv',
    'monarch-api',
  ]);

  const refused = await request('PUT', '/config/import-accounts/2', { replaces: 5 });
  expect(refused.status).toBe(400);
  expect(refused.body.field).toBe('replaces');

  const replaced = await request('PUT', '/config/import-accounts/1', { replaces: 5 });
  expect(replaced.status).toBe(200);
  expect(replaced.body.import_account).not.toHaveProperty('replaces');
  const after = (await request('GET', '/config/import-accounts')).body;
  expect(after.import_accounts.find((a: { id: number }) => a.id === 5).ends_on).toBe('2026-11-01');
  expect(after.overlaps).toEqual([]);
});

it('keeps a cutover a route list leaves out, and clears one sent as null', async () => {
  const view: LedgerRoutesView = (await request('GET', '/config/ledger-routes')).body;
  const business = view.routes.find((r) => r.ledger === 'business')!;
  expect(business).toMatchObject({ books_from: '2026-12-01', adopts_profile: 'business' });
  const routes = view.routes.map(({ ledger, takes, tag, default_contra, hold_model_routing }) => ({
    ledger,
    takes,
    tag,
    default_contra,
    hold_model_routing,
  }));
  const kept: LedgerRoutesView = (await request('PUT', '/config/ledger-routes', { routes })).body;
  expect(kept.routes.find((r) => r.ledger === 'business')!.books_from).toBe('2026-12-01');
  const cleared: LedgerRoutesView = (
    await request('PUT', '/config/ledger-routes', {
      routes: routes.map((r) => (r.ledger === 'business' ? { ...r, books_from: null } : r)),
    })
  ).body;
  expect(cleared.routes.find((r) => r.ledger === 'business')!.books_from).toBeNull();
});

it('refuses the switch until the categories are converted and the accounts mapped', async () => {
  const intake = (await request('GET', '/config/monarch/intake')).body;
  expect(intake).toMatchObject({ intake_mode: 'profiles', conversion: { applied: false } });

  const future = await request('POST', '/config/monarch/switch', {
    cutover: '2999-01-01',
    dry_run: true,
  });
  expect(future.status).toBe(400);
  expect(future.body.field).toBe('cutover');

  const plan: SwitchPlan = (
    await request('POST', '/config/monarch/switch', { cutover: today, dry_run: true })
  ).body.result;
  expect(plan.ready).toBe(false);
  expect(plan.problems.map((p) => p.precondition)).toEqual(['conversion', 'accounts']);
  expect(plan.routes.find((r) => r.ledger === 'business')!.books_from).toBe(today);

  const apply = await request('POST', '/config/monarch/switch', { cutover: today });
  expect(apply.status).toBe(409);
  expect(apply.body.problems).toHaveLength(2);
});

it('converts the categories after a check, refusing a plan that books differently', async () => {
  const proposal = (await request('GET', '/config/categories/convert-monarch')).body.proposal;
  const entries: ConversionEntry[] = proposal.entries;
  expect(entries).toHaveLength(6);
  expect(entries.some((e) => e.category.id !== null)).toBe(true);
  // Two spellings stay apart only because they book differently, as the
  // server collapses spellings whose accounts agree; a merge is offered only
  // where they agree.
  const named = (name: string) => entries.find((e) => e.monarch_names.includes(name))!;
  expect(named('Postage & Delivery').ledger_accounts).not.toEqual(
    named('Postage and Delivery').ledger_accounts,
  );
  expect(named('Courier').ledger_accounts).toEqual(named('Postage & Delivery').ledger_accounts);

  const changed = entries.map((e, i) =>
    i === 0 ? { ...e, ledger_accounts: { business: 'Expenses:Other' } } : e,
  );
  const refused = await request('POST', '/config/categories/convert-monarch', {
    plan: { entries: changed },
    check: true,
  });
  expect(refused.status).toBe(400);
  expect(refused.body.cases[0]).toMatchObject({ monarch_category: 'Software', ledger: 'business' });

  const checked = await request('POST', '/config/categories/convert-monarch', {
    plan: { entries },
    check: true,
  });
  expect(checked.body.result).toMatchObject({ checked: true, rules: 6 });

  const applied = await request('POST', '/config/categories/convert-monarch', {
    plan: { entries },
  });
  expect(applied.body.result.converted).toBe(6);
  const done = (await request('GET', '/config/categories/convert-monarch')).body.proposal;
  expect(done.converted_at).not.toBeNull();
  expect(done.entries).toEqual([]);
});

it('switches once the last Monarch account is mapped, and then stays switched', async () => {
  const created = await request('POST', '/config/import-accounts', {
    source: 'monarch-api',
    source_account: 'mock-acct-102',
    label: 'Example Studio Card',
    enabled: true,
    tags: ['business'],
    ledgers: { main: 'Liabilities:ExampleStudioCard' },
  });
  expect(created.status).toBe(200);
  expect(created.body.import_account.tags).toEqual(['business']);

  const plan: SwitchPlan = (
    await request('POST', '/config/monarch/switch', { cutover: today, dry_run: true })
  ).body.result;
  expect(plan.problems).toEqual([]);
  expect(plan.ready).toBe(true);

  const applied = await request('POST', '/config/monarch/switch', { cutover: today });
  expect(applied.body.result).toMatchObject({ intake_mode: 'store', dry_run: false });
  const intake = (await request('GET', '/config/monarch/intake')).body;
  expect(intake.intake_mode).toBe('store');
  expect((await request('POST', '/config/monarch/switch', { dry_run: true })).status).toBe(409);
});
