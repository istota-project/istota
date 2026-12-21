import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import type { ImportPreview, ImportedTransaction, LedgerSettingsRow, ReviewFlag } from './api';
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

it('serves three ledgers in use and one archived, main the default', async () => {
  const ledgers: LedgerSettingsRow[] = (await request('GET', '/config/ledgers')).body.ledgers;
  expect(ledgers.map((l) => [l.name, l.takes, !!l.archived_at])).toEqual([
    ['main', 'all', false],
    ['business', 'tagged', false],
    ['pl', 'none', false],
    ['archive-2024', 'none', true],
  ]);
  expect(ledgers[0].default).toBe(true);
  expect((await request('GET', '/ledgers')).body.ledgers).toEqual(['main', 'business', 'pl']);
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

it('converts any other statement: OFX and a saved layout at once, a PDF after two reads', async () => {
  const ofx = (await request('POST', '/transactions/import', upload('statement.qfx'))).body;
  expect([ofx.conversion.state, ofx.conversion.method]).toEqual(['done', 'ofx']);
  const saved = (await request('POST', '/transactions/import', upload('bank-layout.csv'))).body;
  expect([saved.conversion.state, saved.conversion.method]).toEqual(['done', 'layout']);

  const sheet = (await request('POST', '/transactions/import', upload('bank-layout.xlsx'))).body;
  expect([sheet.conversion.kind, sheet.conversion.state, sheet.conversion.method]).toEqual([
    'xlsx',
    'done',
    'layout',
  ]);

  const pdf = (await request('POST', '/transactions/import', upload('November.pdf'))).body;
  expect(pdf.conversion.state).toBe('pending');
  const id = pdf.conversion.id;
  expect((await request('GET', `/transactions/conversions/${id}`)).body.conversion.state).toBe(
    'running',
  );
  const done = (await request('GET', `/transactions/conversions/${id}`)).body.conversion;
  expect([done.state, done.method, done.checks.pages]).toEqual(['done', 'pdf', 4]);

  const refused = await request('POST', `/transactions/conversions/${id}/stage`, {});
  expect(refused.status).toBe(422);
  const staged = await request('POST', `/transactions/conversions/${id}/stage`, {
    account: 'Example Bank …0042',
  });
  expect(staged.status).toBe(200);
  expect(staged.body.batch.conversion.method).toBe('pdf');
  expect((await request('POST', `/transactions/conversions/${id}/stage`, {})).status).toBe(409);
});

it('fails a statement named so, and keeps saved layouts to rename and delete', async () => {
  const failing = (await request('POST', '/transactions/import', upload('fail.csv'))).body;
  const id = failing.conversion.id;
  await request('GET', `/transactions/conversions/${id}`);
  const failed = (await request('GET', `/transactions/conversions/${id}`)).body.conversion;
  expect(failed.state).toBe('failed');
  expect(failed.error).toBeTruthy();

  const layouts = (await request('GET', '/config/import-layouts')).body.layouts;
  expect(layouts.length).toBeGreaterThan(0);
  const renamed = await request('PATCH', `/config/import-layouts/${layouts[0].id}`, {
    label: 'Checking',
  });
  expect(renamed.body.layout.label).toBe('Checking');
  expect((await request('DELETE', `/config/import-layouts/${layouts[0].id}`)).status).toBe(200);
});

it('lists what keeps the default ledger from being archived', async () => {
  const refused = await request('POST', '/config/ledgers/main/archive');
  expect(refused.status).toBe(409);
  expect(refused.body.references.map((r: { kind: string }) => r.kind)).toContain('bookings');
});

// The Review page and the transactions list's "Classify…" item read the same
// mock, so it keeps stored rows in every review group and answers each review
// route as the server does.

it('keeps stored rows in every review group, and counts them for the badge', async () => {
  const listed: ImportedTransaction[] = (
    await request('GET', '/transactions/imported?flag=any&limit=500')
  ).body.transactions;
  const flags: ReviewFlag[] = [
    'possible_duplicate',
    'held',
    'model_unsure',
    'uncategorized',
    'model',
    'diverged',
  ];
  for (const flag of flags) {
    expect(listed.some((r) => r.review_flags.includes(flag))).toBe(true);
  }
  for (const row of listed) expect(row.description).not.toMatch(/[a-z]/);
  const counts = (await request('GET', '/transactions/imported/summary')).body.counts;
  expect(counts.total).toBe(listed.length);
  expect(counts.stored).toBeGreaterThan(counts.total);
});

it('marks a transactions-list entry booked from a stored row with its id', async () => {
  const rows = (await request('GET', '/transactions')).body.transactions;
  const linked = rows.filter((t: { imported_id: number | null }) => t.imported_id !== null);
  expect(linked.length).toBeGreaterThan(0);
  const one = await request('GET', `/transactions/imported/${linked[0].imported_id}`);
  expect(one.status).toBe(200);
});

async function storedRow(description: string): Promise<ImportedTransaction> {
  const all: ImportedTransaction[] = (await request('GET', '/transactions/imported?limit=500')).body
    .transactions;
  return all.find((r) => r.description === description)!;
}

it('lists recent imports with their kind and refuses to undo a Monarch batch', async () => {
  const recent = await request('GET', '/transactions/import?limit=10');
  const kinds = recent.body.batches.map((b: { kind: string }) => b.kind);
  expect(kinds).toEqual(expect.arrayContaining(['sync', 'backfill']));
  const sync = recent.body.batches.find((b: { kind: string }) => b.kind === 'sync');
  expect(sync.source_label).toBe('Monarch');
  expect((await request('DELETE', `/transactions/import/${sync.id}`)).status).toBe(409);
  expect((await request('GET', '/transactions/import?limit=0')).status).toBe(400);
});

it('holds, leaves out and adopts business rows by their cutover', async () => {
  const before = await storedRow('NIMBUS DESIGN TOOLS 0041');
  expect(before.bookings.find((b) => b.ledger === 'business')?.reason).toBe('before_books_from');
  const accepted = await request('POST', `/transactions/imported/${before.id}/accept`, {});
  expect(accepted.body.booking.appended).toBe(0);
  const booked = await request('POST', `/transactions/imported/${before.id}/book-into`, {
    ledger: 'business',
  });
  expect(booked.body.booking.appended).toBe(1);
  expect(booked.body.transactions[0].book_into).toEqual(['business']);

  const excluded = await storedRow('PRINTWORKS STUDIO SUPPLY');
  const preview = await request('POST', `/transactions/imported/${excluded.id}/preview`, {});
  const business = preview.body.ledgers.find((l: { ledger: string }) => l.ledger === 'business');
  expect([business.action, business.reason]).toEqual(['excluded', 'before_books_from']);

  const legacy = await storedRow('CODEHOST INC 4470');
  const refused = await request('POST', `/transactions/imported/${legacy.id}/leave-out`, {
    ledger: 'business',
  });
  expect(refused.status).toBe(409);

  const held = await storedRow('TALLY CLOUD HOSTING INV 61');
  const left = await request('POST', `/transactions/imported/${held.id}/leave-out`, {
    ledger: 'business',
  });
  expect(left.body.transactions[0].skip_ledgers).toEqual(['business']);
  expect(left.body.transactions[0].review_flags).toEqual([]);
});

it('replaces a row Monarch re-created, and books an unmapped account once mapped', async () => {
  const dupes = (await request('GET', '/transactions/imported?flag=possible_duplicate')).body
    .transactions as ImportedTransaction[];
  const recreated = dupes.find((r) => r.description === 'HARBOR BAKERY 77')!;
  expect(recreated.duplicate_of?.kind).toBe('replaced');
  const oldId = recreated.review_detail.possible_duplicate!.id;
  const replaced = await request('POST', `/transactions/imported/${recreated.id}/duplicate`, {
    decision: 'replace',
  });
  expect(replaced.status).toBe(200);
  const old: ImportedTransaction = (await request('GET', `/transactions/imported/${oldId}`)).body
    .transaction;
  expect(old.skip).toBe(true);

  const waiting = await storedRow('SKYLINE AIR 2231');
  expect(waiting.review_flags).toEqual(['unmapped_account']);
  expect(waiting.source_account_name).toBe('Example Travel Card');
  const mapped = await request('POST', '/config/import-accounts', {
    source: 'monarch-api',
    source_account: waiting.source_account,
    label: 'Travel card',
    ledgers: { main: 'Liabilities:Card:Travel' },
  });
  expect(mapped.body.rebook).toEqual({ status: 'ok', booked: 2, skipped: {} });
  const after = await storedRow('SKYLINE AIR 2231');
  expect(after.review_flags).toEqual([]);
  expect(after.bookings.map((b) => b.state)).toEqual(['booked']);
});

it('previews, accepts and reclassifies a stored row', async () => {
  const listed: ImportedTransaction[] = (await request('GET', '/transactions/imported?flag=held'))
    .body.transactions;
  const held = listed.find(
    (r) => r.batch_id === 0 && r.bookings.some((b) => b.reason === 'model_tag'),
  )!;
  const preview = await request('POST', `/transactions/imported/${held.id}/preview`, {
    tags: [],
  });
  expect(preview.body.ledgers.map((l: { ledger: string }) => l.ledger)).toEqual(['main']);
  expect(preview.body.ledgers[0].entry).toContain(`import-ref: "fidelity-fullview-csv:${held.id}"`);

  const accepted = await request('POST', `/transactions/imported/${held.id}/accept`, {});
  expect(accepted.body.booking.appended).toBe(1);
  const after: ImportedTransaction = (await request('GET', `/transactions/imported/${held.id}`))
    .body.transaction;
  expect(after.review_flags).toEqual([]);
  expect(after.bookings.every((b) => b.state === 'booked')).toBe(true);

  const changed = await request('PATCH', `/transactions/imported/${held.id}`, { tags: [] });
  expect(changed.body.transaction.class_method).toBe('user');
  expect(changed.body.booking.removed).toBe(1);
  const refused = await request('PATCH', `/transactions/imported/${held.id}`, { colour: 'red' });
  expect(refused.status).toBe(400);
  expect(refused.body.field).toBe('colour');
});

it('books or discards a possible duplicate, and refuses a row that is not one', async () => {
  const dupes: ImportedTransaction[] = (
    await request('GET', '/transactions/imported?flag=possible_duplicate')
  ).body.transactions;
  const discarded = await request('POST', `/transactions/imported/${dupes[0].id}/duplicate`, {
    decision: 'discard',
  });
  expect(discarded.body.transaction.skip).toBe(true);
  const again = await request('POST', `/transactions/imported/${dupes[0].id}/duplicate`, {
    decision: 'book',
  });
  expect(again.status).toBe(409);
});

it('applies a rule to the stored rows it would change, dry run first', async () => {
  const created = await request('POST', '/config/transaction-rules', {
    name: '',
    source: 'fidelity-fullview-csv',
    priority: 100,
    enabled: true,
    note: '',
    conditions: [{ field: 'description', op: 'contains', value: 'STREAMING MONTHLY' }],
    actions: [{ type: 'category', category_id: 21 }],
  });
  expect(created.status).toBe(200);
  const id = created.body.rule.id;
  const dry = await request('POST', `/config/transaction-rules/${id}/apply`, { dry_run: true });
  expect(dry.body.changed).toBe(1);
  expect(dry.body.booking).toBeNull();
  const real = await request('POST', `/config/transaction-rules/${id}/apply`, {
    dry_run: false,
    token: dry.body.token,
  });
  expect(real.body.changed).toBe(1);
  const after = await request('POST', `/config/transaction-rules/${id}/apply`, { dry_run: true });
  expect(after.body.changed).toBe(0);
});

it("keeps split rows with each ledger's postings, and one whose split no longer fits", async () => {
  const phone = await storedRow('BRIGHTLINE WIRELESS 0112');
  expect(phone.splits).toEqual([{ percent: '50', tags: ['business'] }, { rest: true }]);
  const business = phone.bookings.find((b) => b.ledger === 'business')!;
  expect([business.postings, business.amount]).toEqual([
    [{ account: 'Expenses:Business:Internet', amount: '40.00' }],
    '40.00',
  ]);
  expect(phone.bookings.find((b) => b.ledger === 'main')!.amount).toBe('80.00');
  const receipt = await storedRow('HARBORLINE WAREHOUSE 0457');
  expect(receipt.bookings[0].postings?.map((p) => p.amount)).toEqual(['62.40', '18.99', '38.61']);
  const outgrown = await storedRow('HARBORLINE WAREHOUSE 0466');
  expect(outgrown.review_flags).toEqual(['split_unfit']);
  expect((await request('GET', '/transactions/imported/summary')).body.counts.split_unfit).toBe(1);
});

it('previews and saves a split as the server does, and refuses one that does not fit', async () => {
  const row = await storedRow('METRO TRANSIT FARE');
  const splits = [{ percent: '50', tags: ['business'] }, { rest: true }];
  const preview = await request('POST', `/transactions/imported/${row.id}/preview`, { splits });
  expect(preview.body.classification.splits).toEqual(splits);
  const business = preview.body.ledgers.find((l: { ledger: string }) => l.ledger === 'business');
  expect(business.entry).toContain('full-amount:');
  expect(business.entry).toContain('#business');

  const unfit = await request('POST', `/transactions/imported/${row.id}/preview`, {
    splits: [{ amount: '999.00', category_id: 1 }, { rest: true }],
  });
  expect([unfit.status, unfit.body.field]).toEqual([400, 'splits[0].amount']);
  const plain = await request('PATCH', `/transactions/imported/${row.id}`, {
    splits: [{ percent: '10' }, { rest: true }],
  });
  expect([plain.status, plain.body.field]).toEqual([400, 'splits[1]']);

  const saved = await request('PATCH', `/transactions/imported/${row.id}`, { splits });
  expect(saved.body.transaction.bookings.map((b: { ledger: string }) => b.ledger)).toEqual([
    'main',
    'business',
  ]);
  const cleared = await request('PATCH', `/transactions/imported/${row.id}`, { splits: [] });
  const states = cleared.body.transaction.bookings.map((b: { state: string }) => b.state);
  expect(states).toEqual(['booked', 'removed']);
});
