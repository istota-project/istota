import { expect, it, vi } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { mockApi } from '../../../../vite-mock-api';

/** The dev server's config editor: preview, submit, and a status that walks
 *  the way the host applier moves a request, with a `started_at` that moves
 *  after it is applied. */
it('walks a change from preview to applied and moves started_at', async () => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date('2099-01-01T08:00:00Z'));
  let middleware: (req: IncomingMessage, res: ServerResponse, next: () => void) => void;
  const plugin = mockApi();
  (plugin.configureServer as (server: ViteDevServer) => void)({
    middlewares: {
      use: (handler: typeof middleware) => {
        middleware = handler;
      },
    },
  } as ViteDevServer);
  function request(method: string, path: string, body?: unknown) {
    return new Promise<{ status: number; body: any }>((resolve) => {
      const req = Readable.from(body ? [Buffer.from(JSON.stringify(body))] : []) as IncomingMessage;
      req.method = method;
      req.url = `/istota/api${path}`;
      const res = {
        statusCode: 200,
        setHeader() {},
        end(raw: string) {
          resolve({ status: res.statusCode, body: raw ? JSON.parse(raw) : raw });
        },
      } as unknown as ServerResponse;
      middleware(req, res, () => resolve({ status: 404, body: null }));
    });
  }

  try {
    const view = (await request('GET', '/admin/config')).body;
    expect(view.editable).toBe(true);
    const field = view.sections
      .flatMap((s: any) => s.fields)
      .find((f: any) => f.key === 'logging.level');
    expect(field).toMatchObject({ path: ['logging', 'level'], editor: 'choice', in_file: true });
    const startedAt = view.started_at;

    const changeSet = {
      base_digest: view.document_digest,
      ops: [{ op: 'set', path: ['logging', 'level'], value: 'DEBUG' }],
      raw: null,
      secrets: {},
    };
    const stale = await request('POST', '/admin/config/preview', {
      ...changeSet,
      base_digest: 'old',
    });
    expect(stale).toMatchObject({ status: 409, body: { error: 'config_changed' } });
    const preview = await request('POST', '/admin/config/preview', changeSet);
    expect(preview.body).toMatchObject({
      changed: true,
      changed_sections: ['logging'],
      moves: [],
    });
    const moving = await request('POST', '/admin/config/preview', {
      ...changeSet,
      ops: [],
      move_to_file: ['sms.twilio.auth_token'],
    });
    expect(moving.body).toMatchObject({
      changed: true,
      changed_sections: ['sms'],
      secret_names: ['istota_twilio_auth_token'],
      moves: [{ label: 'sms.twilio.auth_token', file: 'istota_twilio_auth_token' }],
    });

    const refused = await request('POST', '/admin/config/requests', changeSet);
    expect(refused).toMatchObject({ status: 403, body: { field: 'code' } });
    const submitted = await request('POST', '/admin/config/requests', {
      ...changeSet,
      step_up: { request_id: 'mock-step-up', code: '123456' },
    });
    expect(submitted.status).toBe(202);
    const id = submitted.body.id;

    const seen: string[] = [];
    for (let i = 0; i < 6; i += 1) {
      seen.push((await request('GET', `/admin/config/requests/${id}`)).body.status);
    }
    expect(seen).toEqual(['pending', 'taken', 'taken', 'applied', 'applied', 'applied']);

    expect((await request('GET', '/admin/config')).body.started_at).toBe(startedAt);
    vi.setSystemTime(new Date('2099-01-01T08:00:05Z'));
    const after = (await request('GET', '/admin/config')).body;
    expect(after.started_at > startedAt).toBe(true);
    expect(
      after.sections.flatMap((s: any) => s.fields).find((f: any) => f.key === 'logging.level')
        .value,
    ).toBe('DEBUG');

    // The history lists the change, and restoring the seeded one previews it as raw text.
    const history = (await request('GET', '/admin/config/requests?limit=50')).body.requests;
    expect(history.map((r: any) => [r.id, r.status])).toEqual([
      [id, 'applied'],
      [1, 'applied'],
    ]);
    const restored = (await request('POST', '/admin/config/requests/1/restore', {})).body;
    expect(restored.change_set).toMatchObject({ ops: [], raw: history[1].document_toml });
    expect(restored.preview.changed).toBe(true);
    const broken = await request('POST', '/admin/config/preview', {
      ...restored.change_set,
      raw: 'level = = 1\n',
    });
    expect(broken).toMatchObject({ status: 400, body: { error: 'invalid_change' } });
    expect(broken.body.errors[0]).toMatch(/does not parse.*line 1/);

    // An uploaded encrypted backup previews its credentials without values and
    // is queued only with the digests its preview returned.
    const upload = {
      format: 'kdbx',
      file: btoa('\x03\xd9\xa2\x9amock'),
      password: 'any',
      keyfile: null,
      base_digest: (await request('GET', '/admin/config')).body.document_digest,
      restore_config: false,
      selected: ['istota_brave_api_key'],
    };
    const opened = await request('POST', '/admin/config/restore/preview', upload);
    expect(opened.status).toBe(200);
    expect(opened.body).not.toHaveProperty('__changeSet');
    expect(opened.body.preview.secret_names).toEqual(['istota_brave_api_key']);
    expect(opened.body.credentials.find((c: any) => c.status === 'host_only').selectable).toBe(
      false,
    );
    const proof = { request_id: 'mock-step-up', code: '123456' };
    const reviewed = {
      ...upload,
      input_digest: opened.body.input_digest,
      preview_digest: opened.body.preview_digest,
      confirm: [],
      step_up: proof,
    };
    const otherSelection = await request('POST', '/admin/config/restore/requests', {
      ...reviewed,
      selected: [],
    });
    expect(otherSelection).toMatchObject({ status: 409, body: { error: 'preview_changed' } });
    const queued = await request('POST', '/admin/config/restore/requests', reviewed);
    expect(queued.status).toBe(202);
  } finally {
    vi.useRealTimers();
  }
});
