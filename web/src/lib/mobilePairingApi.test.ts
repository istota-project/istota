import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  AuthError,
  cancelMobilePairing,
  createMobilePairing,
  getMobilePairing,
  PairingLimitError,
  PairingUnavailableError,
} from './api';

function response(status: number, body?: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: vi.fn(async () => {
      if (body === undefined) throw new SyntaxError('Unexpected end of JSON input');
      return body;
    }),
  } as unknown as Response;
}

afterEach(() => vi.unstubAllGlobals());

describe('QR sign-in code API', () => {
  it('mints with a bodiless POST and returns the code', async () => {
    const minted = { id: 4, payload: '{}', server: 'https://h/istota/', expires_in: 300 };
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => response(201, minted));
    vi.stubGlobal('fetch', fetchMock);
    expect(await createMobilePairing()).toEqual(minted);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/api\/mobile\/pairings$/);
    expect(fetchMock.mock.calls[0][1]?.method).toBe('POST');
    expect(fetchMock.mock.calls[0][1]?.body).toBeUndefined();
  });

  it('names a server with no public https address', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => response(503, { error: 'pairing_unavailable' })),
    );
    await expect(createMobilePairing()).rejects.toBeInstanceOf(PairingUnavailableError);
  });

  it('keeps a database failure apart from a missing address', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => response(503, { error: 'unavailable' })),
    );
    const err = await createMobilePairing().catch((e) => e);
    expect(err).not.toBeInstanceOf(PairingUnavailableError);
    expect(err.status).toBe(503);
  });

  it('names the live-code limit', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => response(429, { error: 'too_many_codes' })),
    );
    await expect(createMobilePairing()).rejects.toBeInstanceOf(PairingLimitError);
  });

  it('reads a status, passing the caller signal through', async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
      response(200, { status: 'signing_in' }),
    );
    vi.stubGlobal('fetch', fetchMock);
    const controller = new AbortController();
    expect(await getMobilePairing(4, { signal: controller.signal })).toEqual({
      status: 'signing_in',
    });
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/api\/mobile\/pairings\/4$/);
    expect(fetchMock.mock.calls[0][1]?.signal).toBe(controller.signal);
  });

  it('cancels with a DELETE answered 204 and no body', async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => response(204));
    vi.stubGlobal('fetch', fetchMock);
    await expect(cancelMobilePairing(4)).resolves.toBeUndefined();
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/api\/mobile\/pairings\/4$/);
    expect(fetchMock.mock.calls[0][1]?.method).toBe('DELETE');
  });

  it('reports a dead session on cancel', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => response(401, { error: 'unauthorized' })),
    );
    await expect(cancelMobilePairing(4)).rejects.toBeInstanceOf(AuthError);
  });
});
