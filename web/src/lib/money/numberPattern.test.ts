import { describe, expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { numberPatternCouldRender, numberPatternError } from './numberPattern';
import cases from './numberPatternCases.json';
import { mockApi } from '../../../vite-mock-api';

// The table tests/money/test_invoicing.py::TestNumberPattern reads too, so the
// field's message is the store's, word for word.

const label = (pattern: string) =>
  JSON.stringify(pattern.length > 40 ? `${pattern.slice(0, 20)}...` : pattern);

describe('numberPatternError', () => {
  it.each(cases.patterns.map((c) => [label(c.pattern), c] as const))(
    'gives %s the store verdict',
    (_name, { pattern, error }) => {
      expect(numberPatternError(pattern)).toBe(error ?? '');
    },
  );

  it('reads blank as the shared INV- sequence, as the store does', () => {
    expect(numberPatternError('')).toBe('');
  });
});

describe('numberPatternCouldRender', () => {
  it.each(cases.could_render.map((c) => [label(c.pattern), JSON.stringify(c.number), c] as const))(
    'answers %s for %s as the store does',
    (_pattern, _number, { pattern, number, expected }) => {
      expect(numberPatternCouldRender(pattern, number)).toBe(expected);
    },
  );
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

  it("refuses a pattern that gives another entity's PDF names", async () => {
    const resp = await request('PUT', '/config/companies/main', {
      number_pattern: 'FV_{seq:2}/{yyyy}',
    });
    expect(resp.status).toBe(400);
    expect(resp.body.error).toContain('one PDF file name');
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
