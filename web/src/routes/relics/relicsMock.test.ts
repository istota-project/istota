/** The dev server's relics: every state the page has is there, in the shapes the server answers. */
import { readFileSync } from 'node:fs';
// @ts-expect-error it has no types of its own
import { JSDOM } from 'jsdom';
import { expect, it, vi } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { mockApi } from '../../../vite-mock-api';
import type { GroupDetail, Relic, RelicList, SharedRelic } from '$lib/api';

function mockServer(prefix = '/istota/api', read: (raw: string) => unknown = JSON.parse) {
  let middleware: (req: IncomingMessage, res: ServerResponse, next: () => void) => void;
  const configure = mockApi().configureServer as (server: ViteDevServer) => void;
  configure({
    middlewares: { use: (handler: typeof middleware) => (middleware = handler) },
  } as unknown as ViteDevServer);
  return (method: string, path: string, sent?: unknown) =>
    new Promise<{ status: number; body: any }>((resolve) => {
      const req = Readable.from(sent ? [Buffer.from(JSON.stringify(sent))] : []) as IncomingMessage;
      req.method = method;
      req.url = `${prefix}${path}`;
      const res = {
        statusCode: 200,
        setHeader() {},
        end(raw: string) {
          resolve({ status: res.statusCode, body: read(raw) });
        },
      } as unknown as ServerResponse;
      middleware(req, res, () => resolve({ status: 0, body: null }));
    });
}

it('has a share in every state, and shares and stops as the server does', async () => {
  const request = mockServer();
  const list = async () => (await request('GET', '/relics')).body.relics as Relic[];
  const relics = await list();
  const shares = relics.map((relic) => relic.share).filter((share) => share !== null);
  for (const state of ['follows', 'older', 'missing'] as const)
    expect(shares.some((share) => share[state])).toBe(true);
  expect(shares.some((share) => share.expires_at === null)).toBe(true);
  const path = `/relics/${relics.find((relic) => !relic.share && !relic.missing)!.id}/share`;
  expect((await request('GET', path)).body.share).toBeNull();
  const { digest, options } = (await request('GET', path)).body;
  const choices = {
    digest,
    version: 'this',
    days: 30,
    link: true,
    users: [options.users[0].id],
    groups: [options.groups[0].id],
    entries: 'apart',
  };
  const made = (await request('POST', path, choices)).body;
  expect(Object.keys(made).sort()).toEqual([
    'digest',
    'options',
    'page_address',
    'share',
    'this_computer_only',
  ]);
  expect(made.share.address).toMatch(/\/r\//);
  expect(made.share.readers).toHaveLength(2);
  const strangers = await request('POST', path, { ...choices, users: ['nobody'] });
  expect(strangers.body.error).toBe('unknown_reader');
  expect(JSON.stringify(await list())).not.toContain('/r/');
  expect((await request('DELETE', path)).status).toBe(204);
  expect((await request('DELETE', path)).status).toBe(404);
});

it('has a relic in every state, and takes links and removals as the server does', async () => {
  const request = mockServer();
  const { relics, max_devices } = (await request('GET', '/relics')).body as {
    relics: Relic[];
    max_devices: number;
  };
  expect(relics.some((relic) => relic.missing)).toBe(true);
  expect(relics.some((relic) => relic.title.length > 100)).toBe(true);
  expect(new Set(relics.map((relic) => Math.min(relic.devices.length, 2)))).toEqual(
    new Set([0, 1, 2]),
  );
  const full = relics.find((relic) => relic.devices.length === max_devices)!;
  const link = (relic: Relic) => request('POST', `/relics/${relic.id}/device-link`);
  expect((await link(full)).body.error).toBe('too_many_devices');

  const others = relics.filter((relic) => relic !== full);
  const made = (await link(others[0])).body;
  expect(Object.keys(made).sort()).toEqual([
    'address',
    'devices',
    'expires_in',
    'this_computer_only',
  ]);
  // The same relic again replaces its link, so only the sixth relic is refused.
  for (const relic of others.slice(0, 5)) expect((await link(relic)).status).toBe(200);
  expect((await link(others[5])).body.error).toBe('too_many_links');

  const [device] = full.devices;
  const path = `/relics/${full.id}/devices/${device.id}`;
  expect((await request('DELETE', path)).status).toBe(204);
  expect((await request('DELETE', path)).status).toBe(404);
  expect((await request('DELETE', `/relics/${full.id}`)).status).toBe(204);
  const left = (await request('GET', '/relics')).body.relics as Relic[];
  expect(left.some((relic) => relic.id === full.id)).toBe(false);
});

it('has a page of its own for every relic with a file, made with the starter or without', async () => {
  const { relics } = (await mockServer()('GET', '/relics')).body as { relics: Relic[] };
  const open = mockServer('', String);
  const pages = new Map<string, string>();
  for (const relic of relics.filter((listed) => !listed.missing)) {
    expect((await open('GET', relic.address)).body).toContain('"state":"open"');
    pages.set(relic.name, (await open('GET', `${relic.address}document`)).body as string);
  }
  expect(new Set(pages.values()).size).toBe(relics.length - 1);
  const starter = readFileSync('../src/istota/relics/starter.html', 'utf-8');
  const rule = /main \{\n[^}]*\}/.exec(starter)![0];
  for (const [name, page] of pages) {
    expect(page).not.toContain('<style id="starter"></style>');
    expect(page.includes(rule)).toBe(name !== 'words');
  }
  const missing = relics.find((listed) => listed.missing)!;
  expect((await open('GET', missing.address)).body).toContain('"state":"missing"');
});

it('opens one as its owner, its reader, a visitor and in the preview, with the view each gets', async () => {
  const open = mockServer('', String);
  const view = async (path: string) => {
    const page = (await open('GET', path)).body as string;
    return JSON.parse(/data-view='([^']*)'/.exec(page)![1]);
  };
  const reader = '/istota/relics/fedcba9876543210/';
  expect(await view('/istota/relics/0123456789abcdef/')).toMatchObject({ data_version: 0 });
  const read = await view(reader);
  expect(read).toMatchObject({
    line: { kind: 'reader', name: 'Erin' },
    check: `${reader}version`,
  });
  expect(read).not.toHaveProperty('data');
  expect((await open('GET', `${reader}document`)).body).toContain('(null, ');
  expect((await view('/r/mock-share')).line.kind).toBe('link');
  expect(await view('/istota/relics/preview/mock/')).toMatchObject({ line: { kind: 'preview' } });
  const ended = await view('/istota/relics/fedcba9876543211/');
  const answer = await open('GET', ended.check);
  expect([answer.status, JSON.parse(answer.body)]).toEqual([403, { error: 'no_access' }]);
});

it('shows entries used together to who shares them and to who reads them', async () => {
  const open = mockServer('', String);
  const view = async (path: string) => {
    const page = (await open('GET', path)).body as string;
    return JSON.parse(/data-view='([^']*)'/.exec(page)![1]);
  };
  const { relics } = (await mockServer()('GET', '/relics')).body as { relics: Relic[] };
  const lent = relics.find((relic) => relic.share?.together)!;
  expect(await view(lent.address)).toMatchObject({
    data: `${lent.address}data`,
    line: { kind: 'owner_together', people: 1, groups: 1 },
  });
  const apart = relics.find((relic) => relic.share?.readers.length && !relic.share.together)!;
  expect(await view(apart.address)).not.toHaveProperty('line');

  const reader = '/istota/relics/fedcba9876543212/';
  const read = await view(reader);
  expect(read).toMatchObject({
    data: `${reader}data`,
    line: { kind: 'reader_together', name: 'Erin' },
  });
  expect(read).not.toHaveProperty('shared');
  await open('PUT', read.data, { set: { 'item:1': 'Milk' } });
  expect((await open('GET', read.document)).body).toContain('"Milk"');
  expect(JSON.parse((await open('GET', read.check)).body).data_version).toBe(1);

  const ended = await view('/istota/relics/fedcba9876543213/');
  for (const [method, path] of [
    ['PUT', ended.data],
    ['GET', ended.check],
  ]) {
    const answer = await open(method, path, method === 'PUT' ? { set: { a: '1' } } : undefined);
    expect([answer.status, JSON.parse(answer.body)]).toEqual([403, { error: 'no_access' }]);
  }
});

it('keeps what two open pages add to one list, and counts each change once', async () => {
  const { relics } = (await mockServer()('GET', '/relics')).body as { relics: Relic[] };
  const { address } = relics.find((relic) => relic.name === 'shopping')!;
  const server = mockServer('', (raw) => raw);
  const put = async (sent: unknown) =>
    JSON.parse((await server('PUT', `${address}data`, sent)).body as string);

  /** One device: the page as the server has it now, and what it writes. */
  const open = async () => {
    const html = (await server('GET', `${address}document`)).body as string;
    const { window } = new JSDOM(html, { runScripts: 'dangerously' });
    const set: Record<string, string> = {};
    window.addEventListener('message', ({ data }: MessageEvent) => {
      if (data.type === 'set') set[data.key] = data.value;
    });
    const add = async (name: string) => {
      const before = Object.keys(set).length;
      window.document.querySelector<HTMLInputElement>('#what')!.value = name;
      window.document.querySelector<HTMLButtonElement>('#add button')!.click();
      await vi.waitFor(() => expect(Object.keys(set)).toHaveLength(before + 1));
    };
    return { set, add, text: () => window.document.querySelector('#items')!.textContent };
  };

  const [phone, laptop] = [await open(), await open()];
  await phone.add('Milk');
  await laptop.add('Eggs');
  expect(await put({ set: phone.set })).toEqual({ before: 0, after: 1 });
  expect(await put({ set: laptop.set })).toEqual({ before: 1, after: 2 });
  expect(await put({ set: laptop.set })).toEqual({ before: 2, after: 2 });
  const { text } = await open();
  expect(text()).toContain('Milk');
  expect(text()).toContain('Eggs');
  const version = JSON.parse((await server('GET', `${address}version`)).body as string);
  expect(version.data_version).toBe(2);
});

it('lists other people’s relics with the title of a page that opens, and none of the user’s own', async () => {
  const request = mockServer();
  const { relics, shared_with_you } = (await request('GET', '/relics')).body as RelicList;
  expect(shared_with_you.some(({ expires_at }) => expires_at === null)).toBe(true);
  expect(shared_with_you.some(({ title }) => title.length > 100)).toBe(true);
  const group = async (id: string) => {
    const detail = (await request('GET', `/groups/${id}`)).body as GroupDetail;
    return { shared: detail.relics!, members: detail.members.map(({ user_id }) => user_id) };
  };
  const groups = [await group('team'), await group('reading-circle')];
  expect((await group('all-users')).shared).toEqual([]);
  for (const { shared, members } of groups)
    for (const { owner } of shared) expect(members).toContain(owner.user_id);

  const open = mockServer('', String);
  const listed = [...shared_with_you, ...groups.flatMap(({ shared }) => shared)];
  for (const { title, address, owner } of listed) {
    const page = (await open('GET', address)).body as string;
    const view = JSON.parse(/data-view='([^']*)'/.exec(page)![1]);
    expect(view).toMatchObject({ state: 'open', title });
    if (owner.user_id !== 'carol') expect(view.line.name).toBe(owner.display_name);
  }
  const ids = (some: { id: string }[]) => some.map(({ id }) => id);
  expect(shared_with_you.every(({ owner }) => owner.user_id !== 'carol')).toBe(true);
  // What Team lists of the user's own is what its Share dialog names Team in.
  const own = groups[0].shared.filter(({ owner }: SharedRelic) => owner.user_id === 'carol');
  expect(ids(own)).toEqual(
    ids(relics.filter(({ share }) => share?.readers.some(({ id }) => id === 'team'))),
  );
  expect(own.length).toBeGreaterThan(0);
});
