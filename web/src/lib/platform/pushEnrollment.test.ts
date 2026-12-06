import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { saveEnrollment, syncEnrollment } from './pushEnrollment';
vi.mock('$app/paths', () => ({ base: '/istota' }));

const binding = '0f8e4b0c-2a6d-4c4e-9a43-6d2f1b8e7c51';
const token = 'ab'.repeat(31) + 'c0ffee';
const push = {
  permissions: vi.fn(async () => ({ permission: 'granted', registered: false })),
  register: vi.fn(async () => ({ permission: 'granted', token, environment: 'sandbox' })),
};
const connection = {
  current: vi.fn(async () => ({
    connectionBinding: binding,
    generation: 3,
    baseURL: 'https://your-host.tld/istota/',
    state: 'active',
  })),
  recordPushRegistration: vi.fn(async () => {}),
};
let devices: Record<string, unknown>[] = [];
let devicesStatus = 200;
const privateDiscovery = { push: { delivery: 'direct', private: { versions: [1] } } };
let discovery: { status: number; body: unknown } = { status: 200, body: privateDiscovery };
const senderKey = { version: 1, key_id: 'S'.repeat(43), public_key: 'P'.repeat(43) };
let senderKeys: (typeof senderKey)[] = [];
let postReplies: { status: number; body: unknown }[] = [];
function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}
const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
  if (url === '/istota/api/push/devices' && init?.method === 'POST') {
    const reply = postReplies.shift() ?? { status: 200, body: { id: 41 } };
    return json(reply.body, reply.status);
  }
  if (url === '/istota/api/mobile/config') return json(discovery.body, discovery.status);
  if (url === '/istota/api/push/sender-key') return json(senderKeys.shift() ?? senderKey);
  if (init?.method === 'DELETE') return json({ ok: true });
  return json({ devices }, devicesStatus);
});
function device(overrides: Record<string, unknown> = {}) {
  return {
    id: 5,
    platform: 'ios',
    app_version: '0.11.2',
    environment: 'sandbox',
    token_tail: 'c0ffee',
    created_at: '2026-10-01T00:00:00Z',
    last_seen_at: null,
    last_error: null,
    ...overrides,
  };
}
function shell(ua: string) {
  Object.defineProperty(navigator, 'userAgent', { value: ua, configurable: true });
}
function posts() {
  return fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST');
}
beforeEach(() => {
  vi.clearAllMocks();
  devices = [device()];
  devicesStatus = 200;
  discovery = { status: 200, body: privateDiscovery };
  senderKeys = [];
  postReplies = [];
  shell('IstotaApp/0.12.0');
  localStorage.clear();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubGlobal('Capacitor', { Plugins: { IstotaPush: push, IstotaConnection: connection } });
});
afterEach(() => {
  vi.unstubAllGlobals();
  shell('Mozilla/5.0');
});
// Registration follows the iOS permission: signed in with notifications allowed means registered.
it('registers this phone when the account has no row for it, and records the receipt', async () => {
  devices = [];
  expect(await syncEnrollment()).toEqual({ state: 'registered', deviceId: 41 });
  expect(posts()).toHaveLength(1);
  expect(JSON.parse(posts()[0][1]!.body as string)).toEqual({
    token,
    environment: 'sandbox',
    platform: 'ios',
    app_version: '0.12.0',
    connection_binding: binding,
    connection_generation: 3,
  });
  expect(connection.recordPushRegistration).toHaveBeenCalledWith({
    registrationId: 41,
    connectionBinding: binding,
    generation: 3,
  });
});

it('re-enrolls a row left by an older app', async () => {
  expect(await syncEnrollment()).toEqual({ state: 'registered', deviceId: 41 });
  expect(posts()).toHaveLength(1);
});

/** Registers once, so this connection holds the receipt for row 41, then lists that row. */
async function registeredHere(overrides: Record<string, unknown> = {}) {
  devices = [];
  await syncEnrollment();
  devices = [device({ id: 41, app_version: '0.12.0', ...overrides })];
  fetchMock.mockClear();
  connection.recordPushRegistration.mockClear();
}

it('leaves a current row this connection registered alone and names it as this device', async () => {
  await registeredHere();
  expect(await syncEnrollment()).toEqual({ state: 'registered', deviceId: 41 });
  expect(posts()).toHaveLength(0);
});

it.each([
  ['in repair', { enrollment_state: 'repair' }],
  ['enrolled under an old sender key', { stale_key: true }],
])('re-enrolls a current row %s', async (_label, overrides) => {
  await registeredHere(overrides);
  await syncEnrollment();
  expect(posts()).toHaveLength(1);
});

// The device list never names a row's binding, so the page keeps the receipt the app took.
it('registers a current row again when this connection holds no receipt for it', async () => {
  devices = [device({ app_version: '0.12.0' })];
  expect(await syncEnrollment()).toEqual({ state: 'registered', deviceId: 41 });
  expect(posts()).toHaveLength(1);
});

it('registers again after the app refused the receipt', async () => {
  devices = [];
  connection.recordPushRegistration.mockRejectedValueOnce(new Error('The connection changed.'));
  expect((await syncEnrollment()).state).toBe('failed');
  devices = [device({ id: 41, app_version: '0.12.0' })];
  await syncEnrollment();
  expect(posts()).toHaveLength(2);
  expect(connection.recordPushRegistration).toHaveBeenCalledTimes(2);
});

it('registers again under a new connection generation', async () => {
  await registeredHere();
  connection.current.mockResolvedValueOnce({
    connectionBinding: binding,
    generation: 4,
    baseURL: 'https://your-host.tld/istota/',
    state: 'active',
  });
  await syncEnrollment();
  expect(posts()).toHaveLength(1);
});

it.each([
  ['another token', { token_tail: '123456' }],
  ['another environment', { environment: 'production' }],
])('registers this phone when the only row is %s', async (_label, overrides) => {
  devices = [device({ app_version: '0.12.0', ...overrides })];
  await syncEnrollment();
  expect(posts()).toHaveLength(1);
});

it('neither asks nor sends when notifications are denied', async () => {
  push.permissions.mockResolvedValueOnce({ permission: 'denied', registered: false });
  expect(await syncEnrollment({ ask: true })).toEqual({
    state: 'not_allowed',
    permission: 'denied',
  });
  expect(push.register).not.toHaveBeenCalled();
  expect(fetchMock).not.toHaveBeenCalled();
});

it('asks for permission only when told to', async () => {
  push.permissions.mockResolvedValue({ permission: 'prompt', registered: false });
  expect(await syncEnrollment()).toEqual({ state: 'not_allowed', permission: 'prompt' });
  expect(push.register).not.toHaveBeenCalled();
  devices = [];
  expect(await syncEnrollment({ ask: true })).toEqual({ state: 'registered', deviceId: 41 });
  expect(push.register).toHaveBeenCalledOnce();
  push.permissions.mockReset();
  push.permissions.mockImplementation(async () => ({ permission: 'granted', registered: false }));
});

it('reports an answer of no to the question', async () => {
  push.permissions.mockResolvedValueOnce({ permission: 'prompt', registered: false });
  push.register.mockResolvedValueOnce({ permission: 'denied', environment: 'sandbox' } as never);
  expect(await syncEnrollment({ ask: true })).toEqual({
    state: 'not_allowed',
    permission: 'denied',
  });
  expect(posts()).toHaveLength(0);
});

it('never asks on a server that sends no notifications', async () => {
  push.permissions.mockResolvedValueOnce({ permission: 'prompt', registered: false });
  discovery = { status: 200, body: { push: { delivery: 'unavailable' } } };
  expect(await syncEnrollment({ ask: true })).toEqual({ state: 'off' });
  expect(push.register).not.toHaveBeenCalled();
  expect(posts()).toHaveLength(0);
});

const relayOnly = {
  push: {
    delivery: 'unavailable',
    private: { versions: [1] },
    relay: { versions: [1], url: 'https://relay.example.com/istota' },
  },
};

it('registers on a relay installation, where discovery says unavailable', async () => {
  onPrivateShell('0.16.0');
  privatePush.preparePrivateRegistration.mockResolvedValueOnce(
    prepared({
      relay: { route_id: 'R'.repeat(22), send_capability: 'C'.repeat(43), lease_expires_at: 1 },
    }),
  );
  devices = [];
  discovery = { status: 200, body: relayOnly };
  expect((await syncEnrollment()).state).toBe('registered');
  expect(privatePush.register).toHaveBeenCalledOnce();
});

it('never asks when the server sends only through a relay this app cannot enroll with', async () => {
  push.permissions.mockResolvedValueOnce({ permission: 'prompt', registered: false });
  discovery = { status: 200, body: relayOnly };
  expect(await syncEnrollment({ ask: true })).toEqual({ state: 'unsupported' });
  expect(push.register).not.toHaveBeenCalled();
});

it('is unsupported when the app has no push plugin', async () => {
  vi.stubGlobal('Capacitor', { Plugins: { IstotaConnection: connection } });
  expect(await syncEnrollment({ ask: true })).toEqual({ state: 'unsupported' });
});

it('reports a signed-out session rather than a failure', async () => {
  devicesStatus = 401;
  expect(await syncEnrollment()).toEqual({ state: 'signed_out' });
  expect(posts()).toHaveLength(0);
});

it('is inert in a browser, and on a shell without the connection plugin', async () => {
  shell('IstotaApp/0.11.2');
  expect(await syncEnrollment({ ask: true })).toEqual({ state: 'unsupported' });
  shell('Mozilla/5.0');
  expect(await syncEnrollment({ ask: true })).toEqual({ state: 'off' });
  expect(push.permissions).not.toHaveBeenCalled();
  expect(fetchMock).not.toHaveBeenCalled();
});

it('reports a failure without throwing', async () => {
  push.register.mockRejectedValueOnce(new Error('PUSH_TOKEN_TIMEOUT'));
  expect(await syncEnrollment()).toEqual({ state: 'failed', message: 'PUSH_TOKEN_TIMEOUT' });
  expect(posts()).toHaveLength(0);
});

it('runs once for callers that overlap', async () => {
  devices = [];
  const [first, second] = await Promise.all([syncEnrollment(), syncEnrollment()]);
  expect(first).toEqual(second);
  expect(push.register).toHaveBeenCalledOnce();
  expect(posts()).toHaveLength(1);
});

// Private enrollment (0.15.0): sender key, native prepare, POST with `private`, native commit.
const preparedToken = 'cd'.repeat(32);
function prepared(overrides: Record<string, unknown> = {}) {
  return {
    content: 'encrypted',
    encryptionPublicKey: 'E'.repeat(43),
    encryptionKeyId: 'F'.repeat(43),
    generation: 'G'.repeat(22),
    token: preparedToken,
    environment: 'production',
    versions: [1],
    ...overrides,
  };
}
const privatePush = {
  ...push,
  preparePrivateRegistration: vi.fn(async (_input: unknown) => prepared()),
  commitPrivateRegistration: vi.fn(async (_input: unknown) => ({})),
  cancelPrivateRegistration: vi.fn(async (_input: unknown) => ({})),
};
const context = {
  connectionBinding: binding,
  generation: 3,
  baseURL: 'https://your-host.tld/istota/',
  state: 'active' as const,
};
const registration = { permission: 'granted' as const, token, environment: 'sandbox' as const };
function onPrivateShell(version = '0.15.0') {
  shell(`IstotaApp/${version}`);
  vi.stubGlobal('Capacitor', {
    Plugins: { IstotaPush: privatePush, IstotaConnection: connection },
  });
}
function postedBodies() {
  return posts().map(([, init]) => JSON.parse(init!.body as string));
}
function urls() {
  return fetchMock.mock.calls.map(([url, init]) => `${init?.method ?? 'GET'} ${url}`);
}
const legacyBody = (version: string) => ({
  token,
  environment: 'sandbox',
  platform: 'ios',
  app_version: version,
  connection_binding: binding,
  connection_generation: 3,
});

it('enrolls privately in five steps and commits before recording the receipt', async () => {
  onPrivateShell();
  await saveEnrollment(registration, context);
  expect(urls()).toEqual([
    'GET /istota/api/mobile/config',
    'GET /istota/api/push/sender-key',
    'POST /istota/api/push/devices',
  ]);
  expect(privatePush.preparePrivateRegistration).toHaveBeenCalledWith({
    binding,
    senderKey: senderKey.public_key,
    senderKeyId: senderKey.key_id,
    versions: [1],
  });
  expect(postedBodies()).toEqual([
    {
      token: preparedToken,
      environment: 'production',
      platform: 'ios',
      app_version: '0.15.0',
      connection_binding: binding,
      connection_generation: 3,
      private: {
        version: 1,
        content: 'encrypted',
        encryption_public_key: 'E'.repeat(43),
        encryption_key_id: 'F'.repeat(43),
        sender_key_id: senderKey.key_id,
        generation: 'G'.repeat(22),
      },
    },
  ]);
  expect(privatePush.commitPrivateRegistration).toHaveBeenCalledWith({
    binding,
    generation: 'G'.repeat(22),
    deviceId: 41,
  });
  expect(connection.recordPushRegistration).toHaveBeenCalledWith({
    registrationId: 41,
    connectionBinding: binding,
    generation: 3,
  });
  expect(privatePush.commitPrivateRegistration.mock.invocationCallOrder[0]).toBeLessThan(
    connection.recordPushRegistration.mock.invocationCallOrder[0],
  );
  expect(privatePush.cancelPrivateRegistration).not.toHaveBeenCalled();
});

it('sends only the version, content and generation for a generic enrollment', async () => {
  onPrivateShell();
  privatePush.preparePrivateRegistration.mockResolvedValueOnce(
    prepared({ content: 'generic', encryptionPublicKey: undefined, encryptionKeyId: undefined }),
  );
  await saveEnrollment(registration, context);
  expect(postedBodies()[0].private).toEqual({
    version: 1,
    content: 'generic',
    generation: 'G'.repeat(22),
  });
  expect(privatePush.commitPrivateRegistration).toHaveBeenCalledOnce();
});

it('cancels the prepared enrollment when the server refuses it', async () => {
  onPrivateShell();
  postReplies = [{ status: 400, body: { detail: 'invalid private enrollment' } }];
  await expect(saveEnrollment(registration, context)).rejects.toThrow('invalid private enrollment');
  expect(privatePush.cancelPrivateRegistration).toHaveBeenCalledWith({
    binding,
    generation: 'G'.repeat(22),
  });
  expect(privatePush.commitPrivateRegistration).not.toHaveBeenCalled();
  expect(connection.recordPushRegistration).not.toHaveBeenCalled();
});

it('restarts once from the sender key when the server says it changed', async () => {
  onPrivateShell();
  const rotated = { version: 1, key_id: 'T'.repeat(43), public_key: 'Q'.repeat(43) };
  senderKeys = [senderKey, rotated];
  postReplies = [{ status: 409, body: { detail: 'sender key changed' } }];
  privatePush.preparePrivateRegistration
    .mockResolvedValueOnce(prepared({ generation: 'G'.repeat(22) }))
    .mockResolvedValueOnce(prepared({ generation: 'H'.repeat(22) }));
  await saveEnrollment(registration, context);
  expect(privatePush.preparePrivateRegistration).toHaveBeenCalledTimes(2);
  expect(privatePush.preparePrivateRegistration).toHaveBeenLastCalledWith({
    binding,
    senderKey: rotated.public_key,
    senderKeyId: rotated.key_id,
    versions: [1],
  });
  expect(privatePush.cancelPrivateRegistration).toHaveBeenCalledOnce();
  expect(privatePush.cancelPrivateRegistration).toHaveBeenCalledWith({
    binding,
    generation: 'G'.repeat(22),
  });
  expect(postedBodies()[1].private.sender_key_id).toBe(rotated.key_id);
  expect(privatePush.commitPrivateRegistration).toHaveBeenCalledWith({
    binding,
    generation: 'H'.repeat(22),
    deviceId: 41,
  });
});

it('gives up after the one retry', async () => {
  onPrivateShell();
  postReplies = [
    { status: 409, body: { detail: 'sender key changed' } },
    { status: 409, body: { detail: 'sender key changed' } },
  ];
  await expect(saveEnrollment(registration, context)).rejects.toThrow('sender key changed');
  expect(posts()).toHaveLength(2);
  expect(privatePush.preparePrivateRegistration).toHaveBeenCalledTimes(2);
  expect(privatePush.cancelPrivateRegistration).toHaveBeenCalledTimes(2);
  expect(privatePush.commitPrivateRegistration).not.toHaveBeenCalled();
});

it('does not retry any other conflict', async () => {
  onPrivateShell();
  postReplies = [{ status: 409, body: { detail: 'private push not offered' } }];
  await expect(saveEnrollment(registration, context)).rejects.toThrow('private push not offered');
  expect(posts()).toHaveLength(1);
  expect(privatePush.cancelPrivateRegistration).toHaveBeenCalledOnce();
});

it('keeps the device registered without its key when the native commit fails', async () => {
  onPrivateShell();
  privatePush.commitPrivateRegistration.mockRejectedValueOnce(
    Object.assign(new Error('CONNECTION_CHANGED'), { code: 'CONNECTION_CHANGED' }),
  );
  await expect(saveEnrollment(registration, context)).rejects.toThrow('CONNECTION_CHANGED');
  expect(privatePush.cancelPrivateRegistration).toHaveBeenCalledWith({
    binding,
    generation: 'G'.repeat(22),
  });
  // The upsert reuses the row id, so a DELETE would also remove the working registration.
  expect(urls().some((u) => u.startsWith('DELETE'))).toBe(false);
  const bodies = postedBodies() as Record<string, unknown>[];
  expect(bodies).toHaveLength(2);
  expect(bodies[1]).not.toHaveProperty('private');
  expect(bodies[1]).toMatchObject({ connection_binding: binding });
  expect(connection.recordPushRegistration).toHaveBeenCalledWith({
    registrationId: 41,
    connectionBinding: binding,
    generation: 3,
  });
});

it('cancels without posting when the app returns an encrypted enrollment with no key', async () => {
  onPrivateShell();
  privatePush.preparePrivateRegistration.mockResolvedValueOnce(
    prepared({ encryptionPublicKey: undefined }),
  );
  await expect(saveEnrollment(registration, context)).rejects.toThrow();
  expect(posts()).toHaveLength(0);
  expect(privatePush.cancelPrivateRegistration).toHaveBeenCalledOnce();
});

it('keeps the plain path on a 0.14.0 shell even when the server offers private push', async () => {
  onPrivateShell('0.14.0');
  await saveEnrollment(registration, context);
  expect(urls()).toEqual(['POST /istota/api/push/devices']);
  expect(postedBodies()).toEqual([legacyBody('0.14.0')]);
  expect(privatePush.preparePrivateRegistration).not.toHaveBeenCalled();
});

it.each([
  ['delivery is unavailable', { push: { delivery: 'unavailable', private: { versions: [1] } } }],
  [
    'the server delivers through a relay',
    {
      push: {
        delivery: 'unavailable',
        private: { versions: [1] },
        relay: { versions: [1], url: 'https://relay.example.com/istota' },
      },
    },
  ],
  ['no private key is advertised', { push: { delivery: 'direct' } }],
  ['only another version is offered', { push: { delivery: 'direct', private: { versions: [2] } } }],
])('keeps the plain path when %s', async (_label, body) => {
  onPrivateShell();
  discovery = { status: 200, body };
  await saveEnrollment(registration, context);
  expect(postedBodies()).toEqual([legacyBody('0.15.0')]);
  expect(privatePush.preparePrivateRegistration).not.toHaveBeenCalled();
  expect(urls()).not.toContain('GET /istota/api/push/sender-key');
});

it('keeps the plain path when discovery cannot be read', async () => {
  onPrivateShell();
  discovery = { status: 503, body: { error: 'mobile_configuration_unavailable' } };
  await saveEnrollment(registration, context);
  expect(postedBodies()).toEqual([legacyBody('0.15.0')]);
  expect(privatePush.preparePrivateRegistration).not.toHaveBeenCalled();
});

it('refreshes a stale row through the private path on a 0.15.0 shell', async () => {
  onPrivateShell();
  devices = [device({ app_version: '0.14.0', token_tail: token.slice(-6) })];
  expect(await syncEnrollment()).toEqual({ state: 'registered', deviceId: 41 });
  expect(postedBodies()[0].private.content).toBe('encrypted');
  expect(privatePush.commitPrivateRegistration).toHaveBeenCalledOnce();
});

// Relay enrollment (0.16.0): the app enrolls with the relay inside prepare and returns the
// route; the page hands it to the registration unchanged and keeps no copy of it.
const relayDiscovery = {
  push: {
    delivery: 'unavailable',
    private: { versions: [1] },
    relay: { versions: [1], url: 'https://relay.example.com/istota' },
  },
};
const sendCapability = 'Kc' + 'q'.repeat(39) + 'Zw';
const route = {
  route_id: 'R'.repeat(21) + 'A',
  send_capability: sendCapability,
  lease_expires_at: 1_800_000_000,
};
function relayPrepared(overrides: Record<string, unknown> = {}) {
  return prepared({ relay: { ...route }, ...overrides });
}
function onRelayShell(returned = relayPrepared()) {
  onPrivateShell('0.16.0');
  discovery = { status: 200, body: relayDiscovery };
  privatePush.preparePrivateRegistration.mockResolvedValueOnce(returned);
}

it('passes the route the app returns into the registration on a relay installation', async () => {
  onRelayShell();
  await saveEnrollment(registration, context);
  expect(urls()).toEqual([
    'GET /istota/api/mobile/config',
    'GET /istota/api/push/sender-key',
    'POST /istota/api/push/devices',
  ]);
  expect(postedBodies()[0].private).toEqual({
    version: 1,
    content: 'encrypted',
    encryption_public_key: 'E'.repeat(43),
    encryption_key_id: 'F'.repeat(43),
    sender_key_id: senderKey.key_id,
    generation: 'G'.repeat(22),
    relay: route,
  });
  expect(privatePush.commitPrivateRegistration).toHaveBeenCalledWith({
    binding,
    generation: 'G'.repeat(22),
    deviceId: 41,
  });
  expect(connection.recordPushRegistration).toHaveBeenCalledOnce();
});

it('enrolls through the direct path on a 0.16.0 shell when the server delivers directly', async () => {
  onPrivateShell('0.16.0');
  privatePush.preparePrivateRegistration.mockResolvedValueOnce(relayPrepared());
  await saveEnrollment(registration, context);
  expect(postedBodies()[0].private.content).toBe('encrypted');
  expect(postedBodies()[0].private).not.toHaveProperty('relay');
});

it.each([
  ['a 0.15.0 shell', '0.15.0', relayDiscovery],
  [
    'a relay of another version',
    '0.16.0',
    {
      push: { ...relayDiscovery.push, relay: { versions: [2], url: 'https://relay.example.com' } },
    },
  ],
  [
    'a relay with no private envelope',
    '0.16.0',
    { push: { delivery: 'unavailable', relay: relayDiscovery.push.relay } },
  ],
])('keeps the plain path on %s', async (_label, version, body) => {
  onPrivateShell(version);
  discovery = { status: 200, body };
  await saveEnrollment(registration, context);
  expect(postedBodies()).toEqual([legacyBody(version)]);
  expect(privatePush.preparePrivateRegistration).not.toHaveBeenCalled();
});

it.each([
  ['no route', { relay: undefined }],
  ['a route with no capability', { relay: { ...route, send_capability: undefined } }],
  ['a lease that is not a whole number', { relay: { ...route, lease_expires_at: '1800000000' } }],
])('cancels without posting when the app returns %s on a relay installation', async (_l, o) => {
  onRelayShell(relayPrepared(o));
  await expect(saveEnrollment(registration, context)).rejects.toThrow(
    'The app returned an unusable private enrollment.',
  );
  expect(posts()).toHaveLength(0);
  expect(privatePush.cancelPrivateRegistration).toHaveBeenCalledOnce();
});

it('says a relay installation needs iOS 17 when the app can only enroll generically', async () => {
  onRelayShell(
    prepared({ content: 'generic', encryptionPublicKey: undefined, encryptionKeyId: undefined }),
  );
  postReplies = [{ status: 409, body: { detail: 'private push not offered' } }];
  await expect(saveEnrollment(registration, context)).rejects.toThrow(
    'Private notifications on this server need iOS 17 or later.',
  );
  // The server is the rule: the generic enrollment goes to it and it refuses.
  expect(postedBodies()[0].private).toEqual({
    version: 1,
    content: 'generic',
    generation: 'G'.repeat(22),
  });
  expect(privatePush.cancelPrivateRegistration).toHaveBeenCalledOnce();
});

it('tells an older app on a relay installation to update', async () => {
  onPrivateShell('0.15.0');
  discovery = { status: 200, body: relayDiscovery };
  postReplies = [{ status: 409, body: { detail: 'private push not offered' } }];
  await expect(saveEnrollment(registration, context)).rejects.toThrow(
    'Update the Istota app to get notifications from this server.',
  );
});

it('says push is off rather than asking a current app to update', async () => {
  // With push off, discovery carries no relay, so a 0.16 app registers plainly.
  onPrivateShell('0.16.0');
  discovery = { status: 200, body: { push: { delivery: 'unavailable' } } };
  postReplies = [{ status: 409, body: { detail: 'push not enabled' } }];
  await expect(saveEnrollment(registration, context)).rejects.toThrow(
    'Notifications are turned off on this server.',
  );
});

it('leaves a relay row for repair rather than re-registering it plainly after a failed commit', async () => {
  onRelayShell();
  privatePush.commitPrivateRegistration.mockRejectedValueOnce(new Error('CONNECTION_CHANGED'));
  await expect(saveEnrollment(registration, context)).rejects.toThrow('CONNECTION_CHANGED');
  expect(privatePush.cancelPrivateRegistration).toHaveBeenCalledOnce();
  // A plain registration is refused under relay delivery, and the app's cancel revokes the
  // route, so the row goes to repair at its next send.
  expect(posts()).toHaveLength(1);
  expect(urls().some((u) => u.startsWith('DELETE'))).toBe(false);
  expect(connection.recordPushRegistration).not.toHaveBeenCalled();
});

function storedText(): string {
  const all: string[] = [];
  for (const storage of [localStorage, sessionStorage]) {
    for (let i = 0; i < storage.length; i++) {
      const key = storage.key(i)!;
      all.push(key, storage.getItem(key) ?? '');
    }
  }
  return all.join('\n') + document.cookie;
}

it.each([
  ['a saved enrollment', () => {}],
  [
    'a refused registration',
    () => {
      postReplies = [{ status: 400, body: { detail: 'invalid private enrollment' } }];
    },
  ],
  [
    'a failed commit',
    () => {
      privatePush.commitPrivateRegistration.mockRejectedValueOnce(new Error('CONNECTION_CHANGED'));
    },
  ],
])('keeps no copy of the send capability after %s', async (_label, arrange) => {
  localStorage.clear();
  sessionStorage.clear();
  const spies = (['log', 'info', 'warn', 'error', 'debug'] as const).map((level) =>
    vi.spyOn(console, level).mockImplementation(() => {}),
  );
  onRelayShell();
  arrange();
  const outcome = await saveEnrollment(registration, context).then(
    () => null,
    (e: Error) => e,
  );
  expect(postedBodies()[0].private.relay.send_capability).toBe(sendCapability);
  expect(storedText()).not.toContain(sendCapability);
  expect(JSON.stringify(spies.map((spy) => spy.mock.calls))).not.toContain(sendCapability);
  expect(JSON.stringify(outcome ?? null)).not.toContain(sendCapability);
  expect(String(outcome?.message ?? '')).not.toContain(sendCapability);
  // The app keeps the management capability; nothing the page hands back to it carries this one.
  const nativeArgs = [
    ...privatePush.commitPrivateRegistration.mock.calls,
    ...privatePush.cancelPrivateRegistration.mock.calls,
    ...connection.recordPushRegistration.mock.calls,
  ];
  expect(JSON.stringify(nativeArgs)).not.toContain(sendCapability);
  for (const spy of spies) spy.mockRestore();
});

// Envelope version 2 (X-Wing): the page passes discovery's versions and registers the one the
// app says its new key is for (#1123).
const xwingKey = 'X'.repeat(1622);
const directV2Discovery = { push: { delivery: 'direct', private: { versions: [1, 2] } } };

it('registers version 2 with the X-Wing key when the app prepares one', async () => {
  onPrivateShell('0.17.0');
  discovery = { status: 200, body: directV2Discovery };
  privatePush.preparePrivateRegistration.mockResolvedValueOnce(
    prepared({ version: 2, encryptionPublicKey: xwingKey, versions: [1, 2] }),
  );
  await saveEnrollment(registration, context);
  expect(privatePush.preparePrivateRegistration).toHaveBeenCalledWith({
    binding,
    senderKey: senderKey.public_key,
    senderKeyId: senderKey.key_id,
    versions: [1, 2],
  });
  expect(postedBodies()[0].private).toEqual({
    version: 2,
    content: 'encrypted',
    encryption_public_key: xwingKey,
    encryption_key_id: 'F'.repeat(43),
    sender_key_id: senderKey.key_id,
    generation: 'G'.repeat(22),
  });
  expect(privatePush.commitPrivateRegistration).toHaveBeenCalledOnce();
});

it('registers version 1 when an older app returns no version though 2 is offered', async () => {
  onPrivateShell('0.16.0');
  discovery = { status: 200, body: directV2Discovery };
  await saveEnrollment(registration, context);
  expect(postedBodies()[0].private.version).toBe(1);
  expect(privatePush.commitPrivateRegistration).toHaveBeenCalledOnce();
});

it('offers only version 1 to the app on a relay installation', async () => {
  onRelayShell();
  await saveEnrollment(registration, context);
  expect(privatePush.preparePrivateRegistration.mock.calls[0][0]).toMatchObject({ versions: [1] });
  expect(postedBodies()[0].private.version).toBe(1);
});

it.each([
  ['a version discovery did not offer', [1], { version: 2, encryptionPublicKey: xwingKey }],
  ['a version that is not 1 or 2', [1, 2], { version: 3 }],
  ['a version that is not a number', [1, 2], { version: '2' }],
  [
    'a generic enrollment for version 2',
    [1, 2],
    { version: 2, content: 'generic', encryptionPublicKey: undefined, encryptionKeyId: undefined },
  ],
])('cancels without posting when the app returns %s', async (_l, versions, overrides) => {
  onPrivateShell('0.17.0');
  discovery = { status: 200, body: { push: { delivery: 'direct', private: { versions } } } };
  privatePush.preparePrivateRegistration.mockResolvedValueOnce(prepared(overrides));
  await expect(saveEnrollment(registration, context)).rejects.toThrow(
    'The app returned an unusable private enrollment.',
  );
  expect(posts()).toHaveLength(0);
  expect(privatePush.cancelPrivateRegistration).toHaveBeenCalledOnce();
});

// A route enrolled for one envelope version refuses every alert sealed for the other, so the
// version the app enrolled the route for must be the one registered (#1124).
const relayV2Discovery = {
  push: { ...relayDiscovery.push, private: { versions: [1, 2] } },
};
function onRelayV2Shell(returned: ReturnType<typeof prepared>) {
  onPrivateShell('0.17.0');
  discovery = { status: 200, body: relayV2Discovery };
  privatePush.preparePrivateRegistration.mockResolvedValueOnce(returned);
}

it('forwards the version the app enrolled the relay route for', async () => {
  onRelayV2Shell(
    relayPrepared({
      version: 2,
      encryptionPublicKey: xwingKey,
      relay: { ...route, envelope_version: 2 },
    }),
  );
  await saveEnrollment(registration, context);
  expect(postedBodies()[0].private).toMatchObject({
    version: 2,
    relay: { ...route, envelope_version: 2 },
  });
});

it('forwards version 1 for a route the app enrolled for version 1', async () => {
  onRelayV2Shell(relayPrepared({ version: 1, relay: { ...route, envelope_version: 1 } }));
  await saveEnrollment(registration, context);
  expect(postedBodies()[0].private).toMatchObject({
    version: 1,
    relay: { ...route, envelope_version: 1 },
  });
});

it('sends no route version when the app reports none', async () => {
  onRelayV2Shell(relayPrepared({ version: 2, encryptionPublicKey: xwingKey }));
  await saveEnrollment(registration, context);
  expect(postedBodies()[0].private.relay).toEqual(route);
});

it.each([
  ['a route enrolled for version 1 under a version 2 key', 2, 1],
  ['a route enrolled for version 2 under a version 1 key', 1, 2],
  ['a route version that is not a number', 2, '2'],
  ['a route version istota does not seal', 2, 3],
])('cancels without posting for %s', async (_l, version, routeVersion) => {
  onRelayV2Shell(
    relayPrepared({
      version,
      encryptionPublicKey: version === 2 ? xwingKey : 'E'.repeat(43),
      relay: { ...route, envelope_version: routeVersion },
    }),
  );
  await expect(saveEnrollment(registration, context)).rejects.toThrow(
    'The app returned an unusable private enrollment.',
  );
  expect(posts()).toHaveLength(0);
  expect(privatePush.cancelPrivateRegistration).toHaveBeenCalledOnce();
});
