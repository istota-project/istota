import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import type { ImportPreview, LedgerSettingsRow } from './api';
import { mockApi } from '../../../vite-mock-api';

// The Import page and the Ledgers section are worked on in the browser against
// this mock, so its synthetic batch has to reach every state the pages draw,
// and its ledgers have to answer as the server does.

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
      const raw = typeof body === 'string' ? body : body ? JSON.stringify(body) : '';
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
const upload = (name: string) =>
  `--x\r\nContent-Disposition: form-data; name="file"; filename="${name}"\r\n\r\nDescription\r\n--x--`;

it('serves two ledgers in use and one archived, main the default', async () => {
  const ledgers: LedgerSettingsRow[] = (await request('GET', '/config/ledgers')).body.ledgers;
  expect(ledgers.map((l) => [l.name, l.takes, !!l.archived_at])).toEqual([
    ['main', 'all', false],
    ['business', 'tagged', false],
    ['archive-2024', 'none', true],
  ]);
  expect(ledgers[0].default).toBe(true);
  expect((await request('GET', '/ledgers')).body.ledgers).toEqual(['main', 'business']);
});

it('stages a batch of about 60 rows reaching every preview state, and commits once mapped', async () => {
  const staged = await request('POST', '/transactions/import', upload('Transactions_a.csv'));
  expect(staged.status).toBe(200);
  const preview: ImportPreview = staged.body.preview;
  expect(preview.rows.length).toBeGreaterThanOrEqual(50);
  const methods = new Set(preview.rows.map((r) => r.classification.class_method));
  expect([...methods].sort()).toEqual(['none', 'rule', 'seed']);
  expect(preview.rows.some((r) => r.state === 'possible_duplicate')).toBe(true);
  expect(preview.rows.some((r) => r.classification.skip)).toBe(true);
  expect(preview.rows.some((r) => r.ledgers.some((l) => l.held))).toBe(true);
  expect(preview.rows.some((r) => r.ledgers.length === 2)).toBe(true);
  expect(preview.unmapped_accounts).toHaveLength(1);
  expect(preview.not_imported).toHaveLength(1);
  expect(preview.counts.before_start).toBeGreaterThan(0);
  expect(preview.parse_errors).toHaveLength(1);
  expect(preview.notices).toHaveLength(1);
  for (const row of preview.rows) expect(row.description).not.toMatch(/[a-z]/);

  const id = staged.body.batch_id;
  const refused = await request('POST', `/transactions/import/${id}/commit`, {});
  expect(refused.status).toBe(409);
  expect(refused.body.unmapped_accounts).toEqual([preview.unmapped_accounts[0].source_account]);

  const mapped = await request('POST', '/config/import-accounts', {
    source: 'fidelity-fullview-csv',
    source_account: preview.unmapped_accounts[0].source_account,
    ledgers: { main: 'Liabilities:Card:Travel' },
  });
  expect(mapped.status).toBe(200);
  const reread: ImportPreview = (await request('GET', `/transactions/import/${id}`)).body.preview;
  expect(reread.unmapped_accounts).toHaveLength(0);
  expect(reread.rows.length).toBeGreaterThan(preview.rows.length);

  const committed = await request('POST', `/transactions/import/${id}/commit`, {});
  expect(committed.status).toBe(200);
  expect(committed.body.classifier_queued).toBe(true);
  let state = committed.body.batch.model_state;
  for (let i = 0; i < 10 && state !== 'done'; i++) {
    state = (await request('GET', `/transactions/import/${id}`)).body.batch.model_state;
  }
  expect(state).toBe('done');
});

it('refuses a file it does not recognise, as staging does', async () => {
  const refused = await request('POST', '/transactions/import', upload('refuse-me.csv'));
  expect(refused.status).toBe(400);
  expect(refused.body.error).toMatch(/doesn't look like/);
});

it('lists what keeps the default ledger from being archived', async () => {
  const refused = await request('POST', '/config/ledgers/main/archive');
  expect(refused.status).toBe(409);
  expect(refused.body.references.map((r: { kind: string }) => r.kind)).toContain('bookings');
});
