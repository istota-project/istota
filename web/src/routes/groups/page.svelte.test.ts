import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { __history } from '../../../vitest-stubs/app-navigation';
import { viewer } from '$lib/fileViewer/store.svelte';
import Groups from './+page.svelte';

const api = vi.hoisted(() => ({}) as ApiDouble);
const identity = vi.hoisted(() => ({
  user: { username: 'alice', bot_name: 'Istota', is_admin: false, features: { workspace: true } },
  reload: vi.fn(),
}));
const notices = vi.hoisted(() => ({ notifyError: vi.fn(), notifyWarning: vi.fn() }));
vi.mock('@minot/ui/stores/notices', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@minot/ui/stores/notices')>()),
  notifyError: notices.notifyError,
  notifyWarning: notices.notifyWarning,
}));
vi.mock('$lib/api', () => api);
vi.mock('$lib/userContext', () => ({ getCurrentUser: () => identity }));
await fillApiDouble(api);
const group = {
  group_id: 'team',
  display_name: 'Team',
  kind: 'team',
  revision: 3,
  role: 'member',
  capabilities: {
    member: true,
    owner: false,
    manage: false,
    read_memory: true,
    edit_memory: true,
    leave: true,
  },
  members: [
    { user_id: 'alice', display_name: 'Alice', role: 'member' },
    { user_id: 'bob', display_name: 'Bob', role: 'owner' },
  ],
  rooms: [{ token: 'room1', name: 'Planning', origin: 'web' }],
  disclosure: {
    memory: 'Groups/team/GROUP.md',
    rooms: [],
    briefings: [],
    files: 'Groups/team/: every member can add, change and delete these files',
  },
};
const notebook = {
  group_id: 'team',
  status: 'readable',
  content: 'Shared plans',
  revision: 'r1',
  bytes: 12,
  max_bytes: 16777216,
  large: false,
  last_change: null,
};
beforeEach(() => {
  vi.clearAllMocks();
  identity.user.is_admin = false;
  __history.reset('/istota/groups/?group=team');
  api.getGroups.mockResolvedValue({ groups: [group] });
  api.getGroup.mockResolvedValue(group);
  api.getGroupMemory.mockResolvedValue(notebook);
  api.saveGroupMemory.mockResolvedValue({ status: 'ok', revision: 'r2', audit_recorded: true });
  api.getGroupMemoryActivity.mockResolvedValue({ entries: [], next_cursor: null });
  api.getGroupUserOptions.mockResolvedValue({
    users: [{ user_id: 'carol', display_name: 'Carol' }],
  });
  api.getChatRooms.mockResolvedValue({ rooms: [] });
  api.getWorkspaceListing.mockResolvedValue({
    place: 'group:team',
    path: '',
    entries: [],
    truncated: false,
    skipped_names: 0,
  });
  api.getWorkspacePlaces.mockResolvedValue({ places: [], notes: [] });
  identity.user.features.workspace = true;
  viewer.close();
});
afterEach(cleanup);
/** The row's badges, read from the element right after the name. */
function badgesBesideName(row: HTMLElement): (string | null)[] {
  const beside = row.querySelector('.index-name')!.parentElement!.nextElementSibling;
  if (!beside?.classList.contains('badges')) return [];
  return [...beside.children].map((el) => el.textContent);
}
async function edit() {
  await fireEvent.click(await screen.findByRole('button', { name: 'Edit notebook' }));
  const box = await screen.findByRole('textbox', { name: 'Group notebook' });
  await fireEvent.input(box, { target: { value: 'Updated plans' } });
  return box;
}
it('opens the notebook on the overview and saves through the shared editor with the audience charter', async () => {
  render(Groups);
  await screen.findByText('Shared plans');
  // The header names the selected group, the way chat names its room, and the
  // body repeats no group heading of its own.
  expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('Team');
  expect(screen.getAllByRole('heading', { name: 'Team' })).toHaveLength(1);
  expect(screen.getByText(/current and future group members/)).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Source' })).toBeNull();
  expect(screen.queryByRole('link', { name: 'Briefings' })).toBeNull();
  expect(await screen.findByRole('link', { name: 'Open in Files' })).toHaveAttribute(
    'href',
    '/files?place=group%3Ateam',
  );
  await edit();
  await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  await waitFor(() =>
    expect(api.saveGroupMemory).toHaveBeenCalledWith('team', 'Updated plans', 'r1'),
  );
});
it('hides the starter GROUP.md comment on the notebook card (ISSUE-964)', async () => {
  api.getGroupMemory.mockResolvedValue({
    ...notebook,
    content: '<!-- Group memory for "Team". Written only when a member asks. -->\n\n# Team\n',
  });
  render(Groups);
  const card = (await screen.findByRole('heading', { name: 'Notebook' })).closest('section')!;
  await waitFor(() => expect(card.querySelector('.markdown h1')).toHaveTextContent('Team'));
  expect(card.textContent).not.toContain('Group memory for');
  expect(card.textContent).not.toContain('<!--');
});
it('preserves a conflicting draft and offers the shared reload action', async () => {
  api.saveGroupMemory.mockRejectedValue(new api.TextFileConflictError());
  render(Groups);
  const box = await edit();
  await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  await screen.findByRole('button', { name: 'Discard mine and reload' });
  expect(box).toHaveValue('Updated plans');
});
it.each([
  ['memory_unreadable', 503],
  ['memory_unreadable', 422],
  ['group_not_found', 404],
])('blocks another save after %s (%s) with an open editor', async (code, status) => {
  api.saveGroupMemory.mockRejectedValue(new api.GroupApiError(status, code, 'Access unavailable'));
  render(Groups);
  await edit();
  await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  await within(screen.getByRole('dialog')).findByText('Access unavailable');
  expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
  expect(api.saveGroupMemory).toHaveBeenCalledTimes(1);
});
it.each([503, 422, 413])(
  'never opens an empty editable notebook after a refused GET (%s)',
  async (status) => {
    api.getGroupMemory.mockRejectedValue(
      new api.GroupApiError(status, 'memory_unreadable', 'Cannot read notebook'),
    );
    render(Groups);
    await screen.findByText('Cannot read notebook');
    expect(screen.queryByRole('button', { name: 'Edit notebook' })).toBeNull();
    expect(screen.queryByRole('textbox', { name: 'Group notebook' })).toBeNull();
  },
);
it('allows creating a confirmed missing notebook and reports a failed audit as a successful save', async () => {
  api.getGroupMemory.mockResolvedValue({ ...notebook, status: 'missing', content: '' });
  api.saveGroupMemory.mockResolvedValue({ status: 'ok', revision: 'r2', audit_recorded: false });
  render(Groups);
  await edit();
  await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  await within(screen.getByRole('dialog')).findByText(
    /Saved, but this change could not be recorded/,
  );
});
it('shows every card on one overview, from a pre-overview view link too', async () => {
  __history.reset('/istota/groups/?group=team&view=rooms');
  render(Groups);
  expect(await screen.findByRole('link', { name: 'Planning' })).toHaveAttribute(
    'href',
    '/chat?room=room1',
  );
  for (const name of ['Notebook', 'Members', 'Rooms', 'Shared files'])
    expect(screen.getByRole('heading', { name })).toBeTruthy();
  expect(screen.queryByRole('navigation', { name: 'Group view' })).toBeNull();
  await screen.findByText('Bob');
  for (const [name, role] of [
    ['Alice', 'Member'],
    ['Bob', 'Owner'],
  ]) {
    expect(screen.getByText(role).classList.contains('badge')).toBe(true);
    expect(badgesBesideName(screen.getByText(name).closest('li')!)).toEqual([role]);
  }
  expect(screen.queryByRole('button', { name: 'Add member' })).toBeNull();
  expect(screen.getByRole('button', { name: 'Leave group' })).toBeTruthy();
});
it('orders linked rooms by latest activity and shows unread counts', async () => {
  api.getGroup.mockResolvedValue({
    ...group,
    rooms: [
      { token: 'old', name: 'Quiet room', origin: 'web' },
      { token: 'new', name: 'Busy room', origin: 'web' },
      { token: 'gone', name: 'Unlisted room', origin: 'talk' },
    ],
  });
  api.getChatRooms.mockResolvedValue({
    rooms: [
      { token: 'old', last_activity: '2026-10-01T10:00:00Z', unread_count: 0 },
      { token: 'new', last_activity: '2026-10-13T10:00:00Z', unread_count: 3 },
    ],
  });
  render(Groups);
  const card = (await screen.findByRole('heading', { name: 'Rooms' })).closest('section')!;
  await within(card).findByText('3');
  expect(
    within(card)
      .getAllByRole('link')
      .map((link) => link.textContent),
  ).toEqual(['Busy room', 'Quiet room', 'Unlisted room']);
  // The count ends the row, after the date, rather than joining the badges.
  const busy = within(card).getByText('Busy room').closest('li')!;
  expect(badgesBesideName(busy)).toEqual([]);
  expect(busy.lastElementChild!.lastElementChild).toHaveTextContent('3');
});
it('lists the newest shared files and opens one in the viewer', async () => {
  api.getWorkspacePlaces.mockResolvedValue({
    places: [{ id: 'group:team', view_root: 'Groups/team' }],
    notes: [],
  });
  api.getWorkspaceListing.mockResolvedValue({
    place: 'group:team',
    path: '',
    entries: [
      { name: 'old.md', kind: 'file', size: 1, modified: 1000, hidden: false },
      { name: 'plans', kind: 'dir', size: null, modified: 3000, hidden: false },
      { name: 'new.md', kind: 'file', size: 1, modified: 2000, hidden: false },
      { name: '.secret', kind: 'file', size: 1, modified: 4000, hidden: true },
    ],
    truncated: false,
    skipped_names: 0,
  });
  render(Groups);
  const card = (await screen.findByRole('heading', { name: 'Shared files' })).closest('section')!;
  await within(card).findByText('new.md');
  expect(within(card).queryByText('.secret')).toBeNull();
  expect(within(card).getByRole('link', { name: 'plans' })).toHaveAttribute(
    'href',
    '/files?place=group%3Ateam&path=plans',
  );
  const names = [...card.querySelectorAll('.index-name')].map((el) => el.textContent);
  expect(names).toEqual(['plans', 'new.md', 'old.md']);
  await fireEvent.click(within(card).getByRole('button', { name: 'new.md' }));
  expect(viewer.state).toEqual({
    mode: 'file',
    path: 'Groups/team/new.md',
    source: { kind: 'workspace' },
  });
  expect(api.getWorkspaceListing).toHaveBeenCalledWith('group:team');
});
it('leaves the files card out without the workspace feature', async () => {
  identity.user.features.workspace = false;
  render(Groups);
  await screen.findByText('Shared plans');
  expect(screen.queryByRole('heading', { name: 'Shared files' })).toBeNull();
  expect(api.getWorkspaceListing).not.toHaveBeenCalled();
});
it('paginates recorded outcomes without claiming a complete history', async () => {
  api.getGroupMemoryActivity
    .mockResolvedValueOnce({
      entries: [
        {
          id: 'new',
          user_id: 'bob',
          ts: '2026-10-10T10:00:00Z',
          source: 'web',
          applied: [{ op: { op: 'edit' }, outcome: 'applied' }],
          rejected: [],
        },
      ],
      next_cursor: 'older',
    })
    .mockResolvedValueOnce({
      entries: [
        {
          id: 'old',
          user_id: 'alice',
          ts: '2026-10-09T10:00:00Z',
          applied: [{ op: { op: 'append' }, outcome: 'applied' }],
          rejected: [],
        },
      ],
      next_cursor: null,
    });
  render(Groups);
  await fireEvent.click(await screen.findByRole('button', { name: 'Recorded changes' }));
  await screen.findByText('edit: applied');
  await fireEvent.click(screen.getByRole('button', { name: 'Load older changes' }));
  await screen.findByText('append: applied');
  expect(api.getGroupMemoryActivity).toHaveBeenLastCalledWith('team', 'older');
  expect(screen.getByText(/Direct file edits may not appear/)).toBeTruthy();
});
it.each([false, true])('renders a private empty state (admin=%s)', async (admin) => {
  identity.user.is_admin = admin;
  api.getGroups.mockResolvedValue({ groups: [] });
  render(Groups);
  await screen.findByText('You do not belong to any groups.');
  expect(Boolean(screen.queryByRole('link', { name: 'Manage groups' }))).toBe(admin);
  expect(api.getGroup).not.toHaveBeenCalled();
});
it('requires history acknowledgement before an owner adds a member', async () => {
  __history.reset('/istota/groups/?group=team');
  api.getGroup.mockResolvedValue({
    ...group,
    role: 'owner',
    capabilities: { ...group.capabilities, manage: true, owner: true },
  });
  api.putGroupMember.mockResolvedValue({ ...group, revision: 4 });
  render(Groups);
  await fireEvent.click(await screen.findByRole('button', { name: 'Add member' }));
  const dialog = await screen.findByRole('dialog', { name: 'Add member' });
  expect(within(dialog).getByText('Groups/team/GROUP.md')).toBeTruthy();
  expect(
    within(dialog).getByText('Groups/team/: every member can add, change and delete these files'),
  ).toBeTruthy();
  const submit = within(dialog).getByRole('button', { name: 'Add member' });
  expect(submit).toBeDisabled();
  await fireEvent.click(within(dialog).getByRole('checkbox'));
  await fireEvent.click(submit);
  await waitFor(() =>
    expect(api.putGroupMember).toHaveBeenCalledWith('team', 'carol', {
      revision: 3,
      role: 'member',
      acknowledge_history: true,
    }),
  );
});

it('lets a member leave with confirmation and refreshes navigation', async () => {
  __history.reset('/istota/groups/?group=team');
  api.deleteGroupMember.mockResolvedValue({ ...group, role: null });
  render(Groups);
  await fireEvent.click(await screen.findByRole('button', { name: 'Leave group' }));
  expect(api.deleteGroupMember).not.toHaveBeenCalled();
  api.getGroups.mockResolvedValue({ groups: [] });
  await fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Leave' }));
  await screen.findByText('You do not belong to any groups.');
  expect(api.deleteGroupMember).toHaveBeenCalledWith('team', 'alice', { revision: 3 });
  expect(identity.reload).toHaveBeenCalled();
});
it('edits owner metadata with the current revision', async () => {
  __history.reset('/istota/groups/?group=team');
  api.getGroup.mockResolvedValue({
    ...group,
    capabilities: { ...group.capabilities, manage: true },
  });
  api.updateGroup.mockResolvedValue({ ...group, revision: 4 });
  render(Groups);
  await fireEvent.click(await screen.findByRole('button', { name: 'Edit group details' }));
  await fireEvent.input(screen.getByRole('textbox', { name: 'Name' }), {
    target: { value: 'Planning team' },
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Save details' }));
  await waitFor(() =>
    expect(api.updateGroup).toHaveBeenCalledWith('team', {
      revision: 3,
      display_name: 'Planning team',
      kind: 'team',
    }),
  );
});
it('offers replacement ownership and reports the backend last-owner refusal in place', async () => {
  __history.reset('/istota/groups/?group=team');
  api.getGroup.mockResolvedValue({
    ...group,
    capabilities: { ...group.capabilities, manage: true },
  });
  api.deleteGroupMember.mockRejectedValue(
    new api.GroupApiError(409, 'last_owner', 'Choose a replacement owner'),
  );
  render(Groups);
  await fireEvent.keyDown(await screen.findByRole('button', { name: 'Actions for Bob' }), {
    key: 'Enter',
  });
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Remove member' }));
  const dialog = await screen.findByRole('dialog', { name: 'Remove member' });
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Remove' }));
  await within(dialog).findByText('Choose a replacement owner');
  api.deleteGroupMember.mockResolvedValue({ ...group, revision: 4 });
  const select = within(dialog).getByRole('button', { name: /^Replacement owner(?: |$)/ });
  await fireEvent.pointerDown(select, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(select, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(select);
  const option = await screen.findByRole('option', { name: 'Alice' });
  await fireEvent.pointerDown(option, { pointerType: 'mouse' });
  await fireEvent.pointerUp(option, { pointerType: 'mouse' });
  await fireEvent.click(option);
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Remove' }));
  await waitFor(() =>
    expect(api.deleteGroupMember).toHaveBeenLastCalledWith('team', 'bob', {
      revision: 3,
      replacement_owner: 'alice',
    }),
  );
});
it('leaves disabled members out of the replacement-owner picker', async () => {
  __history.reset('/istota/groups/?group=team');
  api.getGroup.mockResolvedValue({
    ...group,
    capabilities: { ...group.capabilities, manage: true },
    members: [
      ...group.members,
      { user_id: 'carol', display_name: 'Carol', role: 'member', disabled: true },
    ],
  });
  render(Groups);
  await fireEvent.keyDown(await screen.findByRole('button', { name: 'Actions for Bob' }), {
    key: 'Enter',
  });
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Remove member' }));
  const dialog = await screen.findByRole('dialog', { name: 'Remove member' });
  const select = within(dialog).getByRole('button', { name: /^Replacement owner(?: |$)/ });
  await fireEvent.pointerDown(select, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(select, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(select);
  await screen.findByRole('option', { name: 'Alice' });
  expect(screen.queryByRole('option', { name: 'Carol' })).toBeNull();
});
it('offers a disabled member removal but no role change', async () => {
  __history.reset('/istota/groups/?group=team');
  api.getGroup.mockResolvedValue({
    ...group,
    capabilities: { ...group.capabilities, manage: true },
    members: [
      ...group.members,
      { user_id: 'carol', display_name: 'Carol', role: 'member', disabled: true },
    ],
  });
  render(Groups);
  await fireEvent.keyDown(await screen.findByRole('button', { name: 'Actions for Carol' }), {
    key: 'Enter',
  });
  await screen.findByRole('menuitem', { name: 'Remove member' });
  expect(screen.queryByRole('menuitem', { name: 'Change role' })).toBeNull();
});
it('shows the large warning and lets only an admin retry storage', async () => {
  api.getGroupMemory.mockResolvedValue({ ...notebook, large: true });
  const first = render(Groups);
  await screen.findByText('Large notebook');
  first.unmount();
  identity.user.is_admin = true;
  api.getGroupMemory.mockRejectedValue(
    new api.GroupApiError(
      503,
      'memory_unreadable',
      'Group memory cannot be read',
      'storage_unavailable',
    ),
  );
  api.retryGroupStorage.mockResolvedValue({ storage_available: true });
  render(Groups);
  await screen.findByText(
    'Group storage is unavailable. Notebook editing is disabled until storage is restored.',
  );
  api.getGroupMemory.mockResolvedValue(notebook);
  await fireEvent.click(screen.getByRole('button', { name: 'Retry storage setup' }));
  await screen.findByText('Shared plans');
  expect(api.retryGroupStorage).toHaveBeenCalledWith('team');
});

it('selects a remaining group after leaving the group named in the URL', async () => {
  __history.reset('/istota/groups/?group=team');
  const other = { ...group, group_id: 'other', display_name: 'Other team' };
  api.deleteGroupMember.mockResolvedValue({ ...group, role: null });
  render(Groups);
  await fireEvent.click(await screen.findByRole('button', { name: 'Leave group' }));
  api.getGroups.mockResolvedValue({ groups: [other] });
  api.getGroup.mockImplementation(async (id) => {
    if (id === 'team') throw new api.GroupApiError(404, 'group_not_found', 'Group not found');
    return other;
  });
  await fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Leave' }));
  await waitFor(() =>
    expect(screen.getByRole('link', { name: 'Other team' })).toHaveAttribute(
      'aria-current',
      'page',
    ),
  );
  expect(api.getGroup).toHaveBeenLastCalledWith('other');
});
it('refuses an editor reload after the notebook became unreadable', async () => {
  render(Groups);
  await screen.findByText('Shared plans');
  api.getGroupMemory.mockRejectedValue(
    new api.GroupApiError(422, 'memory_unreadable', 'Notebook cannot be read'),
  );
  await fireEvent.click(screen.getByRole('button', { name: 'Edit notebook' }));
  const dialog = await screen.findByRole('dialog');
  await within(dialog).findByText('Notebook cannot be read');
  expect(within(dialog).queryByRole('textbox')).toBeNull();
  expect(within(dialog).getByRole('button', { name: 'Save' })).toBeDisabled();
});

it('keeps an owner metadata draft when reloading a revision conflict', async () => {
  __history.reset('/istota/groups/?group=team');
  const owned = { ...group, capabilities: { ...group.capabilities, manage: true } };
  api.getGroup.mockResolvedValue(owned);
  api.updateGroup.mockRejectedValueOnce(
    new api.GroupApiError(409, 'revision_conflict', 'Group changed; reload before saving'),
  );
  render(Groups);
  await fireEvent.click(await screen.findByRole('button', { name: 'Edit group details' }));
  await fireEvent.input(screen.getByRole('textbox', { name: 'Name' }), {
    target: { value: 'My draft name' },
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Save details' }));
  await screen.findByText('Group changed; reload before saving');
  const edited = { ...owned, revision: 4, display_name: 'Someone else edited' };
  api.getGroup.mockResolvedValue(edited);
  api.getGroups.mockResolvedValue({ groups: [edited] });
  await fireEvent.click(screen.getByRole('button', { name: 'Reload group details' }));
  await screen.findByRole('link', { name: 'Someone else edited' });
  expect(screen.getByRole('textbox', { name: 'Name' })).toHaveValue('My draft name');
  api.updateGroup.mockResolvedValue({ ...owned, revision: 5 });
  await fireEvent.click(screen.getByRole('button', { name: 'Save details' }));
  await waitFor(() =>
    expect(api.updateGroup).toHaveBeenLastCalledWith('team', {
      revision: 4,
      display_name: 'My draft name',
      kind: 'team',
    }),
  );
});

it('explains automatic membership and future history beside shared content', async () => {
  api.getGroup.mockResolvedValue({
    ...group,
    system_key: 'all_users',
    display_name: 'All users',
    capabilities: { ...group.capabilities, manage: false, leave: false },
  });
  render(Groups);
  await screen.findByText('Everyone in this installation; membership is automatic.');
  expect(screen.getByText(/current and future installation users/)).toBeTruthy();
  for (const name of ['Add member', 'Leave group', 'Edit group details', 'Actions for Bob'])
    expect(screen.queryByRole('button', { name })).toBeNull();
  expect(screen.getByRole('heading', { name: 'Notebook' })).toBeTruthy();
  expect(screen.getByRole('heading', { name: 'Shared files' })).toBeTruthy();
});

it('shows the notebook without an editor to a member who may not change it', async () => {
  api.getGroup.mockResolvedValue({
    ...group,
    system_key: 'all_users',
    capabilities: { ...group.capabilities, edit_memory: false },
  });
  render(Groups);
  await screen.findByText('Shared plans');
  expect(screen.getByRole('button', { name: 'Recorded changes' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Edit notebook' })).toBeNull();
});

it('opens group briefings through Groups when personal Briefings is disabled', async () => {
  api.getGroup.mockResolvedValue({
    ...group,
    capabilities: { ...group.capabilities, read_briefings: true, author_briefings: true },
  });
  api.getGroupBriefings.mockResolvedValue({
    items: [
      {
        id: 1,
        group_id: 'team',
        name: 'digest',
        title: 'Team digest',
        cron: '0 7 * * *',
        enabled: true,
        channel: 'email',
        last_run: { id: 9, state: 'published', published_at: '2026-10-15T07:00:00Z' },
      },
      {
        id: 2,
        group_id: 'team',
        name: 'draft',
        title: 'Research',
        cron: '30 8 * * 1-5',
        enabled: false,
        channel: 'in_app',
      },
    ],
  });
  render(Groups);
  await screen.findByRole('heading', { name: 'Briefings' });
  // An index into Briefings: read the latest edition there, or edit in settings.
  expect(await screen.findByRole('link', { name: 'Team digest' })).toHaveAttribute(
    'href',
    '/briefings/?group=team&briefing=digest&run=9',
  );
  expect(screen.queryByRole('link', { name: 'Research' })).toBeNull();
  const draft = screen.getByText('Research').closest('li')!;
  expect(badgesBesideName(draft)).toEqual(['Draft']);
  expect(within(draft).getByText('Weekdays at 08:30 · In app')).toBeTruthy();
  const published = screen.getByText('Team digest').closest('li')!;
  expect(badgesBesideName(published)).toEqual([]);
  expect(screen.getAllByRole('link', { name: 'Edit' })[0]).toHaveAttribute(
    'href',
    '/briefings/settings/?group=team&briefing=digest',
  );
  expect(screen.getByRole('link', { name: 'New briefing' })).toHaveAttribute(
    'href',
    '/briefings/settings/?group=team&new=1',
  );
  expect(screen.queryByRole('checkbox')).toBeNull();
});

it('labels the group’s rooms apart from linked ones, and says which app they are on', async () => {
  api.getGroup.mockResolvedValue({
    ...group,
    rooms: [
      { token: 'own', name: 'Planning', origin: 'web', membership_source: 'group', room_id: 7 },
      { token: 'linked', name: 'Side room', origin: 'web', membership_source: 'room', room_id: 8 },
      ...(['talk', 'whatsapp'] as const).map((surface, i) => ({
        token: surface,
        name: `Family on ${surface}`,
        origin: surface,
        membership_source: 'room' as const,
        group_run: true,
        surface,
        room_id: 9 + i,
      })),
    ],
  });
  render(Groups);
  const card = (await screen.findByRole('heading', { name: 'Rooms' })).closest('section')!;
  await within(card).findByText('Planning');
  const own = within(card).getByText('Planning').closest('li')!;
  const linked = within(card).getByText('Side room').closest('li')!;
  expect(badgesBesideName(own)).toEqual(['Group room']);
  expect(badgesBesideName(linked)).toEqual(['Linked']);
  const run = (surface: string) => within(card).getByText(`Family on ${surface}`).closest('li')!;
  expect(badgesBesideName(run('talk'))).toEqual(['Group room', 'Talk']);
  expect(badgesBesideName(run('whatsapp'))).toEqual(['Group room', 'WhatsApp']);
  expect(
    within(card).getByText(/One on Talk or WhatsApp has the people who are in it/),
  ).toBeTruthy();
  // Only an owner creates a room.
  expect(within(card).queryByRole('button', { name: 'Create room' })).toBeNull();
});
it('lets an owner create a group room, suggesting General, and reloads the group', async () => {
  const owned = {
    ...group,
    role: 'owner',
    capabilities: { ...group.capabilities, owner: true, manage: true },
    rooms: [],
  };
  api.getGroup.mockResolvedValue(owned);
  api.createGroupRoom.mockResolvedValue({
    group_id: 'team',
    created: true,
    revision: 4,
    room: {
      room_id: 9,
      token: 'rm_new',
      name: 'General',
      origin: 'web',
      membership_source: 'group',
    },
  });
  render(Groups);
  const card = (await screen.findByRole('heading', { name: 'Rooms' })).closest('section')!;
  const field = await within(card).findByRole('textbox', { name: 'Room name' });
  expect((field as HTMLInputElement).value).toBe('General');
  await fireEvent.click(within(card).getByRole('button', { name: 'Create room' }));
  await waitFor(() => expect(api.createGroupRoom).toHaveBeenCalledTimes(1));
  const [id, payload] = api.createGroupRoom.mock.calls[0];
  expect(id).toBe('team');
  expect(payload.name).toBe('General');
  expect(payload.revision).toBe(3);
  expect(typeof payload.request_id).toBe('string');
  expect(payload.request_id.length).toBeGreaterThanOrEqual(8);
  await waitFor(() => expect(api.getGroup.mock.calls.length).toBeGreaterThan(1));
});
it('retries a failed creation with the same request id', async () => {
  api.getGroup.mockResolvedValue({
    ...group,
    role: 'owner',
    capabilities: { ...group.capabilities, owner: true, manage: true },
    rooms: [],
  });
  api.createGroupRoom.mockRejectedValueOnce(new Error('Group management unavailable'));
  api.createGroupRoom.mockResolvedValueOnce({
    group_id: 'team',
    created: false,
    revision: 4,
    room: {
      room_id: 9,
      token: 'rm_new',
      name: 'General',
      origin: 'web',
      membership_source: 'group',
    },
  });
  render(Groups);
  const card = (await screen.findByRole('heading', { name: 'Rooms' })).closest('section')!;
  const create = await within(card).findByRole('button', { name: 'Create room' });
  await fireEvent.click(create);
  await within(card).findByText('Group management unavailable');
  await fireEvent.click(within(card).getByRole('button', { name: 'Create room' }));
  await waitFor(() => expect(api.createGroupRoom).toHaveBeenCalledTimes(2));
  const ids = api.createGroupRoom.mock.calls.map(
    (call: unknown[]) => (call[1] as { request_id: string }).request_id,
  );
  expect(ids[0]).toBe(ids[1]);
});
it('starts another group at the top of the pane', async () => {
  const other = { ...group, group_id: 'ops', display_name: 'Ops' };
  api.getGroups.mockResolvedValue({ groups: [group, other] });
  api.getGroup.mockImplementation(async (id: string) => (id === 'ops' ? other : group));
  render(Groups);
  await screen.findByText('Shared plans');
  const pane = document.querySelector('.shell-main') as HTMLElement;
  pane.scrollTop = 400;
  await fireEvent.click(screen.getByRole('link', { name: 'Ops' }));
  await waitFor(() => expect(api.getGroup).toHaveBeenLastCalledWith('ops'));
  expect(pane.scrollTop).toBe(0);
});

function fileEvent(id: number, event_type: string, path: string | null, name = 'Bob') {
  return {
    id,
    actor_id: name.toLowerCase(),
    user_id: name.toLowerCase(),
    display_name: name,
    event_type,
    path,
    size: null,
    created_at: '2026-11-01T10:00:00Z',
  };
}
const writablePlace = {
  id: 'group:team',
  kind: 'group',
  label: 'Team',
  browsable: true,
  writable: true,
  view_root: 'Groups/team',
};
async function filesCard() {
  return (await screen.findByRole('heading', { name: 'Shared files' })).closest('section')!;
}
it('lists recent file changes from the group detail, newest six, with what they leave out', async () => {
  api.getGroup.mockResolvedValue({
    ...group,
    file_activity: [
      fileEvent(9, 'file_uploaded', 'itinerary.pdf', 'Alice'),
      fileEvent(8, 'folder_created', 'Plans'),
      fileEvent(7, 'file_edited', 'Plans/packing.md'),
      fileEvent(6, 'file_deleted', 'old.txt'),
      fileEvent(5, 'file_uploaded', 'a.txt'),
      fileEvent(4, 'file_uploaded', 'b.txt'),
      fileEvent(3, 'file_uploaded', 'c.txt'),
    ],
  });
  render(Groups);
  const card = await filesCard();
  const list = await within(card).findByRole('list', { name: 'Recent changes' });
  const lines = within(list)
    .getAllByRole('listitem')
    .map((item) => item.querySelector('.change')?.textContent?.replace(/\s+/g, ' ').trim());
  expect(lines).toEqual([
    'Alice uploaded itinerary.pdf',
    'Bob created folder Plans',
    'Bob edited Plans/packing.md',
    'Bob deleted old.txt',
    'Bob uploaded a.txt',
    'Bob uploaded b.txt',
  ]);
  expect(
    within(card).getByText('Changes made by Istota or directly on the server are not listed.'),
  ).toBeTruthy();
});
it('shows no recent changes when the group detail has none', async () => {
  render(Groups);
  const card = await filesCard();
  await within(card).findByText('The group folder is empty.');
  expect(within(card).queryByRole('list', { name: 'Recent changes' })).toBeNull();
  expect(within(card).queryByText(/are not listed/)).toBeNull();
});
it.each([
  ['a read-only place', { ...writablePlace, writable: false }],
  ['no place', null],
])('offers no Upload for %s', async (_label, place) => {
  api.getWorkspacePlaces.mockResolvedValue({ places: place ? [place] : [], notes: [] });
  render(Groups);
  const card = await filesCard();
  await within(card).findByText('The group folder is empty.');
  expect(within(card).queryByRole('button', { name: 'Upload' })).toBeNull();
});
it('uploads into the group root from the card and reloads the files and the activity', async () => {
  api.getWorkspacePlaces.mockResolvedValue({ places: [writablePlace], notes: [] });
  api.uploadWorkspaceFile.mockResolvedValue({
    name: 'notes.txt',
    path: 'notes.txt',
    size: 3,
    recorded: true,
  });
  render(Groups);
  const card = await filesCard();
  await within(card).findByRole('button', { name: 'Upload' });
  const input = within(card).getByLabelText('Upload files') as HTMLInputElement;
  const file = new File(['abc'], 'notes.txt', { type: 'text/plain' });
  const listings = api.getWorkspaceListing.mock.calls.length;
  const details = api.getGroup.mock.calls.length;
  await fireEvent.change(input, { target: { files: [file] } });
  await waitFor(() =>
    expect(api.uploadWorkspaceFile).toHaveBeenCalledWith(
      'group:team',
      '',
      file,
      expect.any(Function),
    ),
  );
  await waitFor(() => expect(api.getWorkspaceListing.mock.calls.length).toBe(listings + 1));
  await waitFor(() => expect(api.getGroup.mock.calls.length).toBe(details + 1));
  expect(notices.notifyError).not.toHaveBeenCalled();
});
it('reports a refused upload through the notice drawer', async () => {
  api.getWorkspacePlaces.mockResolvedValue({ places: [writablePlace], notes: [] });
  api.uploadWorkspaceFile.mockRejectedValue(
    new Error('The group notebook is edited on the Groups page.'),
  );
  render(Groups);
  const card = await filesCard();
  await within(card).findByRole('button', { name: 'Upload' });
  const input = within(card).getByLabelText('Upload files') as HTMLInputElement;
  await fireEvent.change(input, { target: { files: [new File(['x'], 'GROUP.md')] } });
  await waitFor(() =>
    expect(notices.notifyError).toHaveBeenCalledWith(
      'Could not upload GROUP.md: The group notebook is edited on the Groups page.',
    ),
  );
});

it('has a Relics card where the server lists them, and none while relics are off', async () => {
  const relics = [
    {
      id: 'a'.repeat(16),
      title: 'Chores',
      address: `/istota/relics/${'a'.repeat(16)}/`,
      owner: { user_id: 'bob', display_name: 'Bob' },
      expires_at: null,
    },
  ];
  api.getGroup.mockResolvedValue({ ...group, relics });
  render(Groups);
  const card = (await screen.findByRole('heading', { name: 'Relics' })).closest('section')!;
  expect(within(card).getByRole('link', { name: 'Chores' })).toHaveAttribute(
    'href',
    relics[0].address,
  );
  cleanup();
  api.getGroup.mockResolvedValue(group);
  render(Groups);
  await screen.findByRole('heading', { name: 'Shared files' });
  expect(screen.queryByRole('heading', { name: 'Relics' })).toBeNull();
});
it('lists the accounts that answer to the group, and no card without one', async () => {
  api.getGroup.mockResolvedValue({
    ...group,
    accounts: [
      { account_id: 'frontdesk', label: 'Front desk' },
      { account_id: 'bookings', label: 'bookings' },
    ],
  });
  render(Groups);
  const card = (await screen.findByRole('heading', { name: 'Accounts' })).closest('section')!;
  const rows = within(card as HTMLElement).getAllByRole('listitem');
  expect(rows.map((row) => row.textContent?.replace(/\s+/g, ' ').trim())).toEqual([
    'Front desk frontdesk',
    'bookings',
  ]);
  expect(within(card as HTMLElement).queryByRole('button')).toBeNull();
  cleanup();
  api.getGroup.mockResolvedValue({ ...group, accounts: [] });
  render(Groups);
  await screen.findByText('Shared plans');
  expect(screen.queryByRole('heading', { name: 'Accounts' })).toBeNull();
});
