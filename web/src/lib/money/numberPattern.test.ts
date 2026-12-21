import { describe, expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { numberPatternCouldRender, numberPatternError } from './numberPattern';
import { mockApi } from '../../../vite-mock-api';

// The same cases as tests/money/test_invoicing.py::TestNumberPattern, so the
// field's message is the store's.

describe('numberPatternError', () => {
  it.each(['', 'FV/{seq}/{yyyy}', '{yyyy}-{mm}/{seq:4}', 'A.B_C-{seq}', '{seq}'])(
    'accepts %s',
    (pattern) => {
      expect(numberPatternError(pattern)).toBe('');
    },
  );

  it.each([
    ['FV/{yyyy}', 'exactly once'],
    ['{seq}/{seq}', 'exactly once'],
    ['FV/{dd}/{seq}', '{dd} is not a token'],
    ['FV {seq}', 'not allowed'],
    ['FV#{seq}', 'not allowed'],
    ['FV/{seq', 'no closing'],
    ['FV}/{seq}', 'no opening'],
    ['{seq:0}', '1 to 20 digits'],
    ['FV/{seq}/{mm}', '{mm} needs {yyyy}'],
    ['INV-{seq}', 'INV- begins'],
    ['A'.repeat(250) + '{seq}', 'longer than 256'],
  ])('refuses %s', (pattern, reason) => {
    expect(numberPatternError(pattern)).toContain(reason);
  });
});

describe('numberPatternCouldRender', () => {
  it('matches what the pattern could print and nothing else', () => {
    expect(numberPatternCouldRender('FV/{seq}/{yyyy}', 'FV/12/2027')).toBe(true);
    expect(numberPatternCouldRender('FV/{seq:3}/{yyyy}', 'FV/12/2027')).toBe(false);
    expect(numberPatternCouldRender('F.{seq}', 'FX12')).toBe(false);
  });
});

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
      req.url = `/istota/api/money${path}`;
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

describe('the mock refuses a number pattern as the store does', () => {
  const request = mockServer();

  it('refuses a malformed pattern', async () => {
    const resp = await request('PUT', '/config/companies/main', { number_pattern: 'FV/{yyyy}' });
    expect(resp.status).toBe(400);
    expect(resp.body.error).toContain('{seq} must appear exactly once');
  });

  it("refuses another entity's pattern", async () => {
    const resp = await request('PUT', '/config/companies/main', {
      number_pattern: 'FV/{seq}/{yyyy}',
    });
    expect(resp.status).toBe(400);
    expect(resp.body.error).toContain("entity 'jdg' already numbers");
  });

  it("saves an entity's own pattern unchanged, and a new one", async () => {
    const same = await request('PUT', '/config/companies/jdg', {
      name: 'Renamed',
      number_pattern: 'FV/{seq}/{yyyy}',
    });
    expect(same.status).toBe(200);
    const other = await request('PUT', '/config/companies/main', {
      number_pattern: 'M/{seq}/{yyyy}',
    });
    expect(other.status).toBe(200);
    expect(other.body.company.number_pattern).toBe('M/{seq}/{yyyy}');
  });
});
