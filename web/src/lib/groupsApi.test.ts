import { afterEach, expect, it, vi } from 'vitest';
import {
  getAdminGroups,
  getAdminGroup,
  getAdminGroupUserOptions,
  createAdminGroup,
  updateAdminGroup,
  archiveAdminGroup,
  getGroupMemory,
  saveGroupMemory,
  putGroupMember,
  getGroupMemoryActivity,
  GroupApiError,
  addSiteRule,
  removeSiteRule,
  TextFileConflictError,
} from './api';
afterEach(() => vi.unstubAllGlobals());
it('keeps read refusals as errors without content or revision', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          error: 'memory_unreadable',
          message: 'Group memory cannot be read',
          reason: 'storage_unavailable',
        }),
        { status: 503 },
      ),
    ),
  );
  await expect(getGroupMemory('team')).rejects.toMatchObject({
    status: 503,
    code: 'memory_unreadable',
    reason: 'storage_unavailable',
  });
});
it('maps notebook conflicts to the shared editor error', async () => {
  vi.stubGlobal(
    'fetch',
    vi
      .fn()
      .mockResolvedValue(
        new Response(JSON.stringify({ error: 'memory_conflict' }), { status: 409 }),
      ),
  );
  await expect(saveGroupMemory('team', 'draft', 'r1')).rejects.toBeInstanceOf(
    TextFileConflictError,
  );
});
it('preserves membership disclosure and encodes identities and revisions', async () => {
  const fetch = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        error: 'history_acknowledgement_required',
        message: 'Acknowledge history',
        disclosure: { memory: 'GROUP.md', rooms: [], briefings: [] },
      }),
      { status: 409 },
    ),
  );
  vi.stubGlobal('fetch', fetch);
  await expect(
    putGroupMember('a b', 'a/b', { revision: 7, role: 'member' }),
  ).rejects.toBeInstanceOf(GroupApiError);
  expect(fetch).toHaveBeenCalledWith(
    '/api/groups/a%20b/members/a%2Fb',
    expect.objectContaining({
      method: 'PUT',
      credentials: 'same-origin',
      body: JSON.stringify({ revision: 7, role: 'member' }),
    }),
  );
});
it('encodes the opaque activity cursor', async () => {
  const fetch = vi
    .fn()
    .mockResolvedValue(new Response(JSON.stringify({ entries: [], next_cursor: null })));
  vi.stubGlobal('fetch', fetch);
  await getGroupMemoryActivity('team', 'a&b');
  expect(fetch).toHaveBeenCalledWith(
    '/api/groups/team/memory/activity?cursor=a%26b',
    expect.anything(),
  );
});

it('uses admin routes for management without requesting member content', async () => {
  const fetch = vi.fn().mockImplementation(async () => new Response('{}'));
  vi.stubGlobal('fetch', fetch);
  await getAdminGroups();
  await getAdminGroup('a b');
  await getAdminGroupUserOptions();
  await createAdminGroup({
    revision: 0,
    group_id: 'team',
    display_name: 'Team',
    owners: ['alice'],
  });
  await updateAdminGroup('a b', {
    revision: 5,
    user_id: 'alice',
    role: 'owner',
    acknowledge_history: true,
  });
  await archiveAdminGroup('a b', { revision: 6, confirm: true });
  expect(fetch.mock.calls.map(([url]) => url)).toEqual([
    '/api/admin/groups',
    '/api/admin/groups/a%20b',
    '/api/admin/groups/user-options',
    '/api/admin/groups',
    '/api/admin/groups/a%20b',
    '/api/admin/groups/a%20b/archive',
  ]);
  expect(fetch.mock.calls[4][1]).toMatchObject({
    method: 'PATCH',
    credentials: 'same-origin',
    body: JSON.stringify({
      revision: 5,
      user_id: 'alice',
      role: 'owner',
      acknowledge_history: true,
    }),
  });
  expect(fetch.mock.calls[5][1]).toMatchObject({
    method: 'POST',
    body: JSON.stringify({ revision: 6, confirm: true }),
  });
});

it('sends a site rule by host, rule and user, and keeps the field of a refusal', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(
    new Response(JSON.stringify({ error: 'own_host', detail: 'Needed.', field: 'host' }), {
      status: 400,
    }),
  );
  fetch.mockImplementation(async () => new Response('{"ok":true}'));
  vi.stubGlobal('fetch', fetch);
  await expect(
    addSiteRule({ host: 'istota.example', rule: 'block', user_id: '', note: '' }),
  ).rejects.toMatchObject({ status: 400, message: 'Needed.', field: 'host' });
  const row = { note: 'x', set_by: null, set_at: null, blocked_by: null };
  await removeSiteRule({ ...row, host: 'ads.example', rule: 'block', user: null });
  await removeSiteRule({
    ...row,
    host: 'ads.example',
    rule: 'allow',
    user: { user_id: 'dave', display_name: 'Dave' },
  });
  // The server takes exactly these three.
  expect(fetch.mock.calls.slice(1).map(([, init]) => JSON.parse(init.body))).toEqual([
    { host: 'ads.example', rule: 'block', user_id: '' },
    { host: 'ads.example', rule: 'allow', user_id: 'dave' },
  ]);
});
