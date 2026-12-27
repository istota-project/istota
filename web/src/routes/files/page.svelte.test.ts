import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { __history } from '../../../vitest-stubs/app-navigation';
import type { WorkspacePlace } from '$lib/api';
import Workspace from './+page.svelte';
import workspaceSource from './+page.svelte?raw';

const api = vi.hoisted(() => ({}) as ApiDouble);
const openFile = vi.hoisted(() => vi.fn());
vi.mock('$lib/api', () => api);
vi.mock('$lib/fileViewer/store.svelte', () => ({ viewer: { openFile } }));
vi.mock('$lib/userContext', () => ({
  getCurrentUser: () => ({ user: { username: 'alice', bot_name: 'Istota' } }),
}));
await fillApiDouble(api);
const actualApi = await vi.importActual<typeof import('$lib/api')>('$lib/api');
api.chatFileUrl.mockImplementation(actualApi.chatFileUrl);

const home: WorkspacePlace = {
  id: 'home',
  kind: 'home',
  label: 'My files',
  browsable: true,
  writable: true,
  view_root: '/Users/alice',
  reach: {
    private: 'rw',
    shared_member: 'rw',
    restricted: 'none',
    note: 'Personal memory is not loaded into the prompt in shared rooms.',
  },
};
const room: WorkspacePlace = {
  ...home,
  id: 'room:sample',
  kind: 'room',
  label: 'Project room',
  writable: false,
  view_root: '/Channels/sample',
};
const entry = (name: string, kind = 'file', hidden = false) => ({
  name,
  kind,
  hidden,
  size: kind === 'file' ? 1024 : null,
  modified: 1767268800,
});

const configFiles = [
  { name: 'USER.md', kind: 'config', exists: true, size: 2048, editable: true },
  { name: 'CRON.md', kind: 'config', exists: false, size: null, editable: true },
  { name: 'TASKS.md', kind: 'config', exists: false, size: null, editable: false },
  { name: 'HEARTBEAT.md', kind: 'config', exists: false, size: null, editable: true },
  { name: 'skills/notes', kind: 'skill', exists: false, size: null, editable: true },
].map((file) => ({
  ...file,
  view_path: `/Users/alice/Helper/config/${file.name}${file.kind === 'skill' ? '.md' : ''}`,
}));

beforeEach(() => {
  vi.clearAllMocks();
  api.getWorkspacePins = vi.fn().mockResolvedValue({ pins: [] });
  api.putWorkspacePin = vi.fn();
  api.deleteWorkspacePin = vi.fn().mockResolvedValue({ status: 'ok' });
  api.getWorkspaceConfigFiles.mockResolvedValue({ files: configFiles });
  localStorage.clear();
  __history.reset('/istota/files');
  api.getWorkspacePlaces.mockResolvedValue({
    places: [home, room],
    notes: ['Files are stored in a local folder.'],
  });
  api.getWorkspaceListing.mockImplementation(async (place, path) => ({
    place,
    path,
    entries: path
      ? [entry('plan #1.md')]
      : [
          entry('notes & drafts', 'dir'),
          entry('.config', 'file', true),
          entry('outside', 'link'),
          entry('socket', 'other'),
        ],
    truncated: false,
    skipped_names: 0,
  }));
});
afterEach(cleanup);

async function openSection(label: string) {
  const sidebar = await screen.findByRole('complementary');
  await fireEvent.click(await within(sidebar).findByRole('button', { name: new RegExp(label) }));
}

async function openView(label: string) {
  const section = await screen.findByRole('region', { name: 'Istota' });
  await fireEvent.click(await within(section).findByRole('link', { name: label }));
}

async function openActions(name: string) {
  const trigger = await screen.findByRole('button', { name: `Actions for ${name}` });
  await fireEvent.keyDown(trigger, { key: 'Enter' });
}

it('reserves the folder button height while the listing loads', async () => {
  let resolve!: (value: unknown) => void;
  api.getWorkspaceListing.mockReturnValueOnce(
    new Promise((done) => {
      resolve = done;
    }),
  );
  const { container } = render(Workspace);
  await waitFor(() => expect(container.querySelector('.folder-actions')).not.toBeNull());
  const actions = container.querySelector('.folder-actions');
  expect(actions).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'New folder' })).toBeNull();
  // jsdom has no layout; pin the reserved height to the buttons' shared size.
  expect(workspaceSource).toMatch(
    /\.folder-actions\s*\{[^}]*min-height:\s*var\(--control-height-sm\)/,
  );
  resolve({ place: 'home', path: '', entries: [], truncated: false, skipped_names: 0 });
  await screen.findByRole('button', { name: 'New folder' });
  expect(screen.getByRole('button', { name: 'Upload' })).toBeEnabled();
  expect(container.querySelector('.folder-actions')).toBe(actions);
});

it('keeps the standard sidebar uncluttered and shows access beside the folder path', async () => {
  api.getWorkspacePlaces.mockResolvedValue({
    places: [
      home,
      room,
      { ...home, writable: false, id: 'linked:1', kind: 'linked', label: 'Shared folder' },
    ],
    notes: ['Files are stored in a local folder.'],
  });
  const { container } = render(Workspace);
  const sidebar = await screen.findByRole('complementary');
  expect(sidebar.style.getPropertyValue('--sidebar-width')).toBe('220px');
  await openSection('Linked folders');
  await within(sidebar).findByRole('link', { name: 'Shared folder' });
  expect(sidebar.querySelector('.badge')).toBeNull();
  expect(container.querySelector('.folder-toolbar')).toHaveTextContent('Read-write');
  // Straight after the folder's name, not among the buttons.
  expect(container.querySelector('.folder-title .lucide-bot')).not.toBeNull();
  expect(container.querySelector('.folder-actions .badge')).toBeNull();
  await screen.findByRole('link', { name: 'notes & drafts' });
  expect(container.querySelector('details')).not.toHaveAttribute('open');
  expect(screen.getByText('Files are stored in a local folder.')).toBeTruthy();
  expect(screen.getByText('Guest turn or unasked task')).toBeTruthy();
  expect(screen.getByText('No access')).toBeTruthy();
  const legend = container.querySelector('details .reach-legend')!;
  expect(legend).toHaveTextContent(
    'in the sidebar means your tasks can reach that place, in any of your rooms. A room folder is reached only in that room, and a group folder in a shared room only when everyone there is in the group. Places without it are visible to you only.',
  );
  expect(within(legend as HTMLElement).getByRole('img', { name: 'The robot icon' })).toBeTruthy();
});

it('marks the places a task can reach and describes the mark without renaming the link', async () => {
  render(Workspace);
  const sidebar = await screen.findByRole('complementary');
  const link = await within(sidebar).findByRole('link', { name: 'My files' });
  const description = 'Istota can read and change these files';
  expect(link).toHaveAccessibleName('My files');
  expect(link).toHaveAccessibleDescription(description);
  const describedBy = link.getAttribute('aria-describedby')!;
  expect(link.querySelector(`[id="${describedBy}"]`)).toHaveTextContent(description);
  expect(sidebar.querySelector('.reach-legend')).toBeNull();
  await openView('Rooms');
  const rooms = await screen.findByRole('region', { name: 'Rooms' });
  expect(within(rooms).getByText('Read-write')).toBeTruthy();
  expect(within(rooms).getByText("Each room's folder.")).toBeTruthy();
  expect(
    within(rooms).getByText('Istota can read and change these files, each only in its own room.'),
  ).toBeTruthy();
});

it('leaves the Nextcloud row unmarked', async () => {
  api.getWorkspacePlaces.mockResolvedValue({
    places: [
      {
        ...home,
        writable: false,
        id: 'nextcloud',
        kind: 'nextcloud',
        label: 'Nextcloud',
        view_root: null,
        reach: { private: 'none', shared_member: 'none', restricted: 'none', note: '' },
      },
    ],
    notes: [],
  });
  api.getWorkspaceListing.mockResolvedValue({
    place: 'nextcloud',
    path: '',
    entries: [],
    truncated: false,
    skipped_names: 0,
  });
  render(Workspace);
  const sidebar = await screen.findByRole('complementary');
  await openSection('Connections');
  const link = await within(sidebar).findByRole('link', { name: 'Nextcloud' });
  expect(link).not.toHaveAttribute('aria-describedby');
  expect(link.querySelector('.task-reach')).toBeNull();
});

it('keeps untrusted room labels inert in the sidebar and breadcrumbs', async () => {
  api.getWorkspacePlaces.mockResolvedValue({
    places: [{ ...room, label: '<b>Project room</b>' }],
    notes: [],
  });
  const { container } = render(Workspace);
  await openView('Rooms');
  const rooms = await screen.findByRole('region', { name: 'Rooms' });
  await fireEvent.click(within(rooms).getByRole('link', { name: '<b>Project room</b>' }));
  expect(container.querySelector('b')).toBeNull();
  const breadcrumbs = screen.getByRole('navigation', { name: 'Folder path' });
  expect(within(breadcrumbs).getByRole('link', { name: '<b>Project room</b>' })).toBeTruthy();
});

it('navigates encoded folders and breadcrumbs through history, and opens home files in the viewer', async () => {
  render(Workspace);
  await fireEvent.click(await screen.findByRole('link', { name: 'notes & drafts' }));
  await fireEvent.click(await screen.findByRole('button', { name: 'plan #1.md' }));
  expect(openFile).toHaveBeenCalledWith('/Users/alice/notes & drafts/plan #1.md');
  expect(new URL(location.href).searchParams.get('path')).toBe('notes & drafts');
  const breadcrumbs = screen.getByRole('navigation', { name: 'Folder path' });
  await fireEvent.click(within(breadcrumbs).getByRole('link', { name: 'My files' }));
  await screen.findByRole('link', { name: 'notes & drafts' });
  __history.back();
  await screen.findByRole('button', { name: 'plan #1.md' });
  __history.forward();
  await screen.findByRole('link', { name: 'notes & drafts' });
});

it('loads the folder from a direct URL and keeps symbolic links and other entries inert', async () => {
  __history.reset('/istota/files?place=home&path=notes%20%26%20drafts');
  const first = render(Workspace);
  await screen.findByRole('button', { name: 'plan #1.md' });
  expect(api.getWorkspaceListing).toHaveBeenCalledWith('home', 'notes & drafts');
  first.unmount();
  __history.reset('/istota/files');
  render(Workspace);
  const link = await screen.findByText('outside');
  expect(link.closest('a,button')).toBeNull();
  await fireEvent.click(link);
  expect(openFile).not.toHaveBeenCalled();
  expect(screen.getByText('socket').closest('a,button')).toBeNull();
});

it('persists hidden entries and explains partial listings', async () => {
  api.getWorkspaceListing.mockResolvedValue({
    place: 'home',
    path: '',
    entries: [entry('.config', 'file', true)],
    truncated: true,
    skipped_names: 2,
  });
  const first = render(Workspace);
  await screen.findByText('No visible files in this folder.');
  expect(screen.queryByRole('button', { name: '.config' })).toBeNull();
  await fireEvent.click(screen.getByRole('checkbox', { name: 'Show hidden' }));
  await screen.findByRole('button', { name: '.config' });
  expect(screen.getByText('Showing the first 2,000 entries.')).toBeTruthy();
  expect(screen.getByText("2 entries with names that can't be shown.")).toBeTruthy();
  first.unmount();
  render(Workspace);
  expect(await screen.findByRole('button', { name: '.config' })).toBeTruthy();
});

it('keeps files without a viewer root inert', async () => {
  api.getWorkspacePlaces.mockResolvedValue({ places: [{ ...room, view_root: null }], notes: [] });
  __history.reset('/istota/files?place=room%3Asample&path=notes');
  render(Workspace);
  expect((await screen.findByText('plan #1.md')).closest('a,button')).toBeNull();
});

it('shows an unavailable place without falling back to home', async () => {
  __history.reset('/istota/files?place=room%3Aremoved');
  render(Workspace);
  await screen.findByText('This place is no longer available.');
  expect(api.getWorkspaceListing).not.toHaveBeenCalled();
});

it('keeps a failed folder retryable and ignores a late result after navigation', async () => {
  let resolve!: (value: unknown) => void;
  api.getWorkspaceListing.mockReturnValueOnce(
    new Promise((done) => {
      resolve = done;
    }),
  );
  render(Workspace);
  await openView('Rooms');
  await fireEvent.click(await screen.findByRole('link', { name: 'Project room' }));
  await screen.findByRole('link', { name: 'notes & drafts' });
  resolve({
    place: 'home',
    path: '',
    entries: [entry('stale.txt')],
    truncated: false,
    skipped_names: 0,
  });
  await waitFor(() => expect(screen.queryByText('stale.txt')).toBeNull());
  api.getWorkspaceListing.mockRejectedValueOnce(new Error('Folder not found.'));
  await fireEvent.click(screen.getByRole('link', { name: 'notes & drafts' }));
  await screen.findByText('Folder not found.');
  await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  await screen.findByText('plan #1.md');
});

it('shows the empty state when there are no places', async () => {
  api.getWorkspacePlaces.mockResolvedValue({ places: [], notes: [] });
  render(Workspace);
  await screen.findByText('No files or connections are available.');
});

it('recovers from a failed places request', async () => {
  api.getWorkspacePlaces.mockRejectedValueOnce(new Error('Unavailable'));
  render(Workspace);
  await screen.findByText('Could not load your files.');
  await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  await screen.findByRole('link', { name: 'notes & drafts' });
});

it('shows connection reach without requesting a directory listing', async () => {
  api.getWorkspacePlaces.mockResolvedValue({
    places: [
      {
        ...home,
        writable: false,
        id: 'drive',
        kind: 'drive',
        label: 'Google Drive',
        browsable: false,
        view_root: null,
        reach: { private: 'skill', shared_member: 'skill', restricted: 'none', note: null },
      },
    ],
    notes: [],
  });
  render(Workspace);
  await screen.findByText('This connection is reached through a skill during a task.');
  expect(api.getWorkspaceListing).not.toHaveBeenCalled();
  expect(screen.queryByRole('checkbox', { name: 'Show hidden' })).toBeNull();
});

describe('shares from other servers (#849)', () => {
  const share: WorkspacePlace = {
    ...home,
    writable: false,
    id: 'share:7',
    kind: 'share',
    label: 'Taxes 2026',
    browsable: true,
    view_root: null,
    remote: { host: 'cloud.example.org', access: 'write', kind: 'folder' },
    reach: { private: 'skill', shared_member: 'skill', restricted: 'none', note: null },
  };
  const people = {
    owner: 'carol@cloud.example.org',
    owner_display_name: 'Carol',
    shared_by: null,
    shared_by_display_name: null,
  };
  const sharing = (shares: object[], pending: object[] = []) => ({
    feeds: [],
    max_feeds: 10,
    can_add: true,
    ocm: { enabled: true, federated_id: 'alice@bot.example.com', pending, shares },
  });
  const accepted = {
    id: 7,
    name: 'Taxes 2026',
    ...people,
    host: 'cloud.example.org',
    access: 'write',
    state: 'active',
    kind: 'folder',
    last_reason: null,
    created_at: '2026-10-25T10:00:00Z',
    accepted_at: '2026-10-25T10:05:00Z',
  };

  beforeEach(() => {
    api.getWorkspacePlaces.mockResolvedValue({
      places: [home, share],
      notes: [],
      share_index: true,
    });
    api.getSharing.mockResolvedValue(sharing([accepted]));
    api.shareFileUrl.mockImplementation(actualApi.shareFileUrl);
  });

  it('lists them in one index in the bot section, never one sidebar row each', async () => {
    api.getSharing.mockResolvedValue(
      sharing(
        [accepted, { ...accepted, id: 8, name: 'Lease.pdf', kind: 'file', access: 'read' }],
        [
          {
            id: 9,
            name: 'Photos',
            ...people,
            host: 'cloud.example.org',
            reoffer: false,
            created_at: null,
          },
        ],
      ),
    );
    render(Workspace);
    const sidebar = await screen.findByRole('complementary');
    await openView('From other servers');
    expect(within(sidebar).queryByRole('link', { name: 'Taxes 2026' })).toBeNull();
    const shares = await screen.findByRole('list', { name: 'Shared folders' });
    expect(within(shares).getByRole('link', { name: 'Taxes 2026' })).toHaveAttribute(
      'href',
      '/files?place=share%3A7',
    );
    // A file share opens as its one file rather than as a folder.
    expect(within(shares).getByRole('link', { name: 'Lease.pdf' })).toHaveAttribute(
      'href',
      '/api/workspace/share/file?place=share%3A8&path=',
    );
    await fireEvent.click(within(shares).getByRole('link', { name: 'Lease.pdf' }));
    expect(openFile).toHaveBeenCalledWith('', {
      kind: 'share',
      place: 'share:8',
      name: 'Lease.pdf',
    });
    expect(shares).toHaveTextContent(
      'Folder · from Carol (carol@cloud.example.org) · cloud.example.org',
    );
    // Ruled record rows like the other indexes, without the place id the Settings card shows.
    expect(within(shares).getAllByRole('listitem')[0]).toHaveClass('record-row--divided');
    expect(shares).not.toHaveTextContent('share:7');
    // The last entry in the bot's section.
    const entries = within(sidebar).getByRole('region', { name: 'Istota' }).querySelectorAll('a');
    expect(entries[entries.length - 1]).toHaveTextContent('From other servers');
    const offers = screen.getByRole('list', { name: 'Folder offers' });
    expect(within(offers).getByRole('button', { name: 'Accept Photos' })).toBeInTheDocument();
    expect(within(offers).getByRole('button', { name: 'Decline Photos' })).toBeInTheDocument();
  });

  it('browses a share like a folder and opens its files from the share', async () => {
    api.getWorkspaceListing.mockResolvedValue({
      place: 'share:7',
      path: '',
      entries: [{ ...entry('notes.txt'), share_path: 'notes.txt' }],
      truncated: false,
      skipped_names: 0,
      access: 'read',
      root_kind: 'folder',
    });
    __history.reset('/istota/files?place=share:7');
    render(Workspace);
    await fireEvent.click(await screen.findByRole('button', { name: 'notes.txt' }));
    expect(api.getWorkspaceListing).toHaveBeenCalledWith('share:7', '');
    expect(openFile).toHaveBeenCalledWith('notes.txt', {
      kind: 'share',
      place: 'share:7',
      name: 'notes.txt',
    });
    // The access the provider gave for this listing, not the one stored before.
    await screen.findByText(
      /Read-only · from Carol \(carol@cloud\.example\.org\) · cloud\.example\.org/,
    );
    const path = screen.getByRole('navigation', { name: 'Folder path' });
    expect(within(path).getByRole('link', { name: 'From other servers' })).toBeInTheDocument();
    await openActions('notes.txt');
    expect(await screen.findByRole('menuitem', { name: 'Download' })).toHaveAttribute(
      'href',
      '/api/workspace/share/file?place=share%3A7&path=notes.txt',
    );
  });

  it('opens on the index when shares are all there is', async () => {
    api.getWorkspacePlaces.mockResolvedValue({ places: [], notes: [], share_index: true });
    api.getSharing.mockResolvedValue(sharing([]));
    render(Workspace);
    expect(await screen.findByText('No folder offers are waiting.')).toBeInTheDocument();
    expect(screen.queryByText('No files or connections are available.')).toBeNull();
    expect(screen.queryByText('This place is no longer available.')).toBeNull();
    // Configuration and scripts live in My files, which this user has none of.
    const section = await screen.findByRole('region', { name: 'Istota' });
    expect(within(section).queryByRole('link', { name: 'Configuration' })).toBeNull();
    expect(within(section).queryByRole('link', { name: 'Scripts' })).toBeNull();
    expect(within(section).getByRole('link', { name: 'From other servers' })).toBeInTheDocument();
  });
});

it.each([
  ['room', '/Channels/sample'],
  ['group', '/Groups/team'],
  ['linked', '/linked/notes'],
] as const)('opens %s files in the shared viewer', async (kind, view_root) => {
  api.getWorkspacePlaces.mockResolvedValue({
    places: [{ ...home, id: kind, kind, view_root }],
    notes: [],
  });
  __history.reset(`/istota/files?place=${kind}&path=notes`);
  render(Workspace);
  await fireEvent.click(await screen.findByRole('button', { name: 'plan #1.md' }));
  expect(openFile).toHaveBeenCalledWith(`${view_root}/notes/plan #1.md`);
});

it('creates a folder in the open home directory and refreshes it', async () => {
  api.createWorkspaceFolder.mockResolvedValue({ path: 'notes & drafts/New folder' });
  render(Workspace);
  await fireEvent.click(await screen.findByRole('link', { name: 'notes & drafts' }));
  await fireEvent.click(screen.getByRole('button', { name: 'New folder' }));
  await fireEvent.input(screen.getByRole('textbox', { name: 'Folder name' }), {
    target: { value: 'New folder' },
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Create folder' }));
  await waitFor(() =>
    expect(api.createWorkspaceFolder).toHaveBeenCalledWith('home', 'notes & drafts', 'New folder'),
  );
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(api.getWorkspaceListing).toHaveBeenLastCalledWith('home', 'notes & drafts');
});

it('uploads sequentially to the captured folder and keeps server errors on each row', async () => {
  let finish!: (value: unknown) => void;
  api.uploadWorkspaceFile.mockReturnValueOnce(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  api.uploadWorkspaceFile.mockRejectedValueOnce(new Error('file exceeds 100 MB'));
  const { container } = render(Workspace);
  await screen.findByRole('button', { name: 'Upload' });
  const files = [new File(['one'], 'one.txt'), new File(['two'], 'two.txt')];
  await fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files } });
  await waitFor(() => expect(api.uploadWorkspaceFile).toHaveBeenCalledTimes(1));
  await fireEvent.click(screen.getByRole('link', { name: 'notes & drafts' }));
  finish({ name: 'one.txt', path: 'one.txt', size: 3 });
  await screen.findByText('file exceeds 100 MB');
  expect(api.uploadWorkspaceFile.mock.calls.map((args) => args[0])).toEqual(['home', 'home']);
  expect(api.uploadWorkspaceFile.mock.calls.map((args) => args[1])).toEqual(['', '']);
  expect(api.uploadWorkspaceFile.mock.calls.map((args) => args[2])).toEqual(files);
});

it('shows folder conflicts in the dialog and hides writes for other places', async () => {
  api.createWorkspaceFolder.mockRejectedValue(new Error('A file or folder already exists.'));
  render(Workspace);
  await fireEvent.click(await screen.findByRole('button', { name: 'New folder' }));
  await fireEvent.input(screen.getByRole('textbox', { name: 'Folder name' }), {
    target: { value: 'Notes' },
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Create folder' }));
  await screen.findByText('A file or folder already exists.');
  await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  await openView('Rooms');
  await fireEvent.click(screen.getByRole('link', { name: 'Project room' }));
  expect(screen.queryByRole('button', { name: 'Upload' })).toBeNull();
  expect(screen.queryByRole('button', { name: 'New folder' })).toBeNull();
});

describe('a group place', () => {
  const family: WorkspacePlace = {
    ...home,
    id: 'group:family',
    kind: 'group',
    label: 'Family',
    view_root: '/Groups/family',
  };
  function showGroup(place: WorkspacePlace, entries = [entry('a.txt'), entry('Plans', 'dir')]) {
    api.getWorkspacePlaces.mockResolvedValue({ places: [home, place], notes: [] });
    api.getWorkspaceListing.mockImplementation(async (id, path) => ({
      place: id,
      path,
      entries,
      truncated: false,
      skipped_names: 0,
    }));
    __history.reset(`/istota/files?place=${encodeURIComponent(place.id)}`);
    return render(Workspace);
  }

  it('offers every write when the server says it is writable', async () => {
    const { container } = showGroup(family);
    await screen.findByRole('button', { name: 'New folder' });
    expect(screen.getByRole('button', { name: 'Upload' })).toBeEnabled();
    expect(container.querySelector('input[type="file"]')).not.toBeNull();
    expect(screen.getByRole('button', { name: 'Delete selected' })).toBeInTheDocument();
    await openActions('a.txt');
    expect(await screen.findByRole('menuitem', { name: 'Edit' })).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: 'Delete' })).toBeInTheDocument();
  });

  it('offers no write when the server says it is not', async () => {
    showGroup({ ...family, writable: false });
    await screen.findByRole('button', { name: 'a.txt' });
    expect(screen.queryByRole('button', { name: 'New folder' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Upload' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Delete selected' })).toBeNull();
    await openActions('a.txt');
    await screen.findByRole('menuitem', { name: 'Download' });
    expect(screen.queryByRole('menuitem', { name: 'Edit' })).toBeNull();
    expect(screen.queryByRole('menuitem', { name: 'Delete' })).toBeNull();
  });

  it('uploads to the group and names it on the row and in the folder dialog', async () => {
    api.uploadWorkspaceFile.mockResolvedValue({ name: 'one.txt', path: 'one.txt', size: 3 });
    const { container } = showGroup(family);
    await screen.findByRole('button', { name: 'Upload' });
    const file = new File(['one'], 'one.txt');
    await fireEvent.change(container.querySelector('input[type="file"]')!, {
      target: { files: [file] },
    });
    await waitFor(() =>
      expect(api.uploadWorkspaceFile).toHaveBeenCalledWith(
        'group:family',
        '',
        file,
        expect.any(Function),
      ),
    );
    const uploads = screen.getByRole('region', { name: 'Uploads' });
    expect(within(uploads).getByText('Family')).toBeInTheDocument();
    expect(within(uploads).queryByText(/My files/)).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'New folder' }));
    expect(within(screen.getByRole('dialog')).getByText('Create in Family')).toBeInTheDocument();
    await fireEvent.input(screen.getByRole('textbox', { name: 'Folder name' }), {
      target: { value: 'Trips' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Create folder' }));
    await waitFor(() =>
      expect(api.createWorkspaceFolder).toHaveBeenCalledWith('group:family', '', 'Trips'),
    );
  });

  it('keeps an upload on the place it was queued in', async () => {
    let finish!: (value: unknown) => void;
    api.uploadWorkspaceFile.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const { container } = showGroup(family);
    await screen.findByRole('button', { name: 'Upload' });
    await fireEvent.change(container.querySelector('input[type="file"]')!, {
      target: { files: [new File(['one'], 'one.txt')] },
    });
    await waitFor(() => expect(api.uploadWorkspaceFile).toHaveBeenCalledTimes(1));
    await fireEvent.click(screen.getByRole('link', { name: 'My files' }));
    await waitFor(() => expect(api.getWorkspaceListing).toHaveBeenLastCalledWith('home', ''));
    const loads = api.getWorkspaceListing.mock.calls.length;
    finish({ name: 'one.txt', path: 'one.txt', size: 3 });
    await screen.findByText('Uploaded');
    expect(within(screen.getByRole('region', { name: 'Uploads' })).getByText('Family'));
    // My files is on screen, so a finished group upload does not reload it.
    expect(api.getWorkspaceListing.mock.calls.length).toBe(loads);
  });

  it('sends edits and deletions to the group, and says who loses a deleted file', async () => {
    api.getWorkspaceTextFile.mockResolvedValue({ content: 'a\n', revision: 'rev-0', exists: true });
    api.deleteWorkspaceEntry.mockResolvedValue({ status: 'ok' });
    showGroup(family);
    await openActions('a.txt');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
    await waitFor(() =>
      expect(api.getWorkspaceTextFile).toHaveBeenCalledWith('group:family', '', 'a.txt'),
    );
    expect(screen.getByText('Plain text. Saved in Family.')).toBeInTheDocument();
    await fireEvent.click(screen.getAllByRole('button', { name: 'Close' }).at(-1)!);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await openActions('a.txt');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Delete' }));
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByText('Delete a.txt for everyone in Family')).toBeInTheDocument();
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    await waitFor(() =>
      expect(api.deleteWorkspaceEntry).toHaveBeenCalledWith('group:family', '', 'a.txt'),
    );
  });

  it("keeps the group's notebook and memories folder out of reach at its root", async () => {
    showGroup(family, [entry('GROUP.md'), entry('memories', 'dir'), entry('a.txt')]);
    await openActions('GROUP.md');
    const edit = await screen.findByRole('menuitem', { name: 'Edit' });
    expect(edit).toHaveAttribute('href', '/groups?group=family');
    expect(screen.queryByRole('menuitem', { name: 'Delete' })).toBeNull();
    await fireEvent.keyDown(edit, { key: 'Escape' });
    await openActions('memories');
    await screen.findByRole('menuitem', { name: 'Pin' });
    expect(screen.queryByRole('menuitem', { name: 'Delete' })).toBeNull();
    expect(screen.getByRole('checkbox', { name: 'Select GROUP.md' })).toBeDisabled();
    expect(screen.getByRole('checkbox', { name: 'Select memories' })).toBeDisabled();
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Select all visible items' }));
    expect(screen.getByText('1 selected')).toBeInTheDocument();
  });

  it('treats the same names in a subfolder as ordinary files', async () => {
    api.getWorkspacePlaces.mockResolvedValue({ places: [home, family], notes: [] });
    api.getWorkspaceListing.mockResolvedValue({
      place: 'group:family',
      path: 'Plans',
      entries: [entry('group.md'), entry('memories', 'dir')],
      truncated: false,
      skipped_names: 0,
    });
    __history.reset('/istota/files?place=group%3Afamily&path=Plans');
    render(Workspace);
    await openActions('group.md');
    expect(await screen.findByRole('menuitem', { name: 'Edit' })).not.toHaveAttribute('href');
    expect(screen.getByRole('menuitem', { name: 'Delete' })).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'Select memories' })).toBeEnabled();
  });
});

it('shows share state and a separate Nextcloud action while preserving the viewer', async () => {
  api.getWorkspaceListing.mockResolvedValue({
    place: 'home',
    path: '',
    truncated: false,
    skipped_names: 0,
    entries: [
      {
        ...entry('plan.md'),
        share: { kind: 'user', count: 2 },
        nextcloud_url: 'https://cloud.example.com/apps/files/files?dir=%2FShared',
      },
    ],
    notes: ['Nextcloud share state is unavailable.'],
  });
  render(Workspace);
  await openActions('plan.md');
  const link = await screen.findByRole('menuitem', { name: 'Open in Nextcloud' });
  expect(link).toHaveAttribute('href', 'https://cloud.example.com/apps/files/files?dir=%2FShared');
  expect(link).toHaveAttribute('target', '_blank');
  expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  expect(screen.getByText('Shared · 2')).toBeTruthy();
  expect(screen.getByText('Nextcloud share state is unavailable.')).toBeTruthy();
  await fireEvent.keyDown(link, { key: 'Escape' });
  await fireEvent.click(screen.getByRole('button', { name: 'plan.md' }));
  expect(openFile).toHaveBeenCalledWith('/Users/alice/plan.md');
});

const drivePlace: WorkspacePlace = {
  ...home,
  writable: false,
  id: 'drive',
  kind: 'drive',
  label: 'Google Drive',
  view_root: null,
  reach: { private: 'skill', shared_member: 'skill', restricted: 'none', note: null },
};
const driveItem = (id: string, name: string, is_folder = false) => ({
  id,
  name,
  is_folder,
  mime_type: is_folder ? 'application/vnd.google-apps.folder' : 'application/pdf',
  size: null,
  modified: null,
  web_url: `https://drive.google.com/file/d/${id}/view`,
});
function withDrive() {
  api.getWorkspacePlaces.mockResolvedValue({ places: [home, drivePlace], notes: [] });
  __history.reset('/istota/files?place=drive');
}

it('browses Drive roots and folders, preserves readable breadcrumbs, and opens safe links', async () => {
  withDrive();
  api.getWorkspaceDriveListing.mockImplementation(async (folder) => ({
    items:
      folder === 'root'
        ? [driveItem('folder_12345', '<b>Plans / drafts</b>', true)]
        : [driveItem('file_123456', 'Budget.pdf')],
    next_page_token: null,
  }));
  const { container } = render(Workspace);
  const folder = await screen.findByRole('link', { name: '<b>Plans / drafts</b>' });
  expect(folder.querySelector('b')).toBeNull();
  await fireEvent.click(folder);
  const file = await screen.findByRole('link', { name: 'Budget.pdf' });
  expect(file).toHaveAttribute('target', '_blank');
  expect(file).toHaveAttribute('rel', 'noopener noreferrer');
  expect(api.getWorkspaceDriveListing).toHaveBeenLastCalledWith('folder_12345');
  expect(
    within(screen.getByRole('navigation', { name: 'Folder path' })).getByText(
      '<b>Plans / drafts</b>',
    ),
  ).toBeTruthy();
  expect(container.querySelector('time')).toBeNull();
  expect(screen.queryByText('Show hidden')).toBeNull();
  const saved = location.pathname + location.search;
  cleanup();
  __history.reset(saved);
  render(Workspace);
  await screen.findByRole('link', { name: 'Budget.pdf' });
  expect(
    within(screen.getByRole('navigation', { name: 'Folder path' })).getByText(
      '<b>Plans / drafts</b>',
    ),
  ).toBeTruthy();
  __history.reset(screen.getByRole('link', { name: 'Shared with me' }).getAttribute('href')!);
  await waitFor(() => expect(api.getWorkspaceDriveListing).toHaveBeenLastCalledWith('shared'));
  expect(openFile).not.toHaveBeenCalled();
});

it('only pages Drive on demand and discards pages after navigation', async () => {
  withDrive();
  let finish!: (value: unknown) => void;
  api.getWorkspaceDriveListing.mockResolvedValueOnce({
    items: [driveItem('file_123456', 'First.pdf')],
    next_page_token: 'next',
  });
  api.getWorkspaceDriveListing.mockReturnValueOnce(new Promise((resolve) => (finish = resolve)));
  api.getWorkspaceDriveListing.mockResolvedValue({
    items: [driveItem('shared_12345', 'Shared.pdf')],
    next_page_token: null,
  });
  render(Workspace);
  await screen.findByRole('link', { name: 'First.pdf' });
  expect(api.getWorkspaceDriveListing).toHaveBeenCalledTimes(1);
  await fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
  expect(api.getWorkspaceDriveListing).toHaveBeenLastCalledWith('root', 'next');
  __history.reset(screen.getByRole('link', { name: 'Shared with me' }).getAttribute('href')!);
  await screen.findByRole('link', { name: 'Shared.pdf' });
  finish({ items: [driveItem('late_123456', 'Late.pdf')], next_page_token: 'next' });
  await waitFor(() => expect(screen.queryByText('Late.pdf')).toBeNull());
  expect(screen.queryByText('First.pdf')).toBeNull();
});

it('shows the Connections path when Drive access is off', async () => {
  withDrive();
  api.getWorkspaceDriveListing.mockRejectedValue(new Error('drive_not_granted'));
  render(Workspace);
  await screen.findByText('Drive access is off');
  expect(screen.getByRole('link', { name: 'Connections' })).toHaveAttribute(
    'href',
    '/settings/connections',
  );
});

it('retries a failed next page in place and avoids duplicate rows', async () => {
  withDrive();
  api.getWorkspaceDriveListing.mockResolvedValueOnce({
    items: [driveItem('file_123456', 'First.pdf')],
    next_page_token: 'same',
  });
  api.getWorkspaceDriveListing.mockRejectedValueOnce(
    new Error('Could not load Google Drive. Try again.'),
  );
  api.getWorkspaceDriveListing.mockResolvedValueOnce({
    items: [driveItem('file_123456', 'First.pdf'), driveItem('next_123456', 'Next.pdf')],
    next_page_token: 'same',
  });
  render(Workspace);
  await screen.findByRole('link', { name: 'First.pdf' });
  await fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
  await screen.findByRole('alert');
  expect(screen.getByRole('link', { name: 'First.pdf' })).toBeTruthy();
  await fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
  await screen.findByRole('link', { name: 'Next.pdf' });
  expect(screen.getAllByRole('link', { name: 'First.pdf' })).toHaveLength(1);
  expect(api.getWorkspaceDriveListing).toHaveBeenCalledTimes(3);
  expect(api.getWorkspaceDriveListing).toHaveBeenLastCalledWith('root', 'same');
});

it('links to Connections when Google rejects a stored credential', async () => {
  withDrive();
  api.getWorkspaceDriveListing.mockRejectedValue(
    new Error('Google rejected the stored credential. Reconnect in Settings.'),
  );
  render(Workspace);
  await screen.findByText('Google rejected the stored credential. Reconnect in Settings.');
  expect(screen.getByRole('link', { name: 'Connections' })).toHaveAttribute(
    'href',
    '/settings/connections',
  );
});

it('pins a file from its row and removes it from the Pinned section', async () => {
  __history.reset('/istota/files?place=home&path=notes');
  api.putWorkspacePin.mockImplementation(async (body) => ({
    pin: { ...body, id: 1, available: true, is_dir: false },
  }));
  render(Workspace);
  await openActions('plan #1.md');
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Pin' }));
  expect(api.putWorkspacePin).toHaveBeenCalledWith({
    provider: 'workspace',
    ref: '/Users/alice/notes/plan #1.md',
    name: 'plan #1.md',
    mime_type: null,
    web_url: null,
  });
  await openActions('plan #1.md');
  const unpin = await screen.findByRole('menuitem', { name: 'Unpin' });
  await fireEvent.keyDown(unpin, { key: 'Escape' });
  const pinned = await screen.findByRole('region', { name: 'Pinned files' });
  await fireEvent.click(within(pinned).getByRole('button', { name: /Pinned/ }));
  await fireEvent.click(within(pinned).getByRole('button', { name: 'plan #1.md' }));
  expect(openFile).toHaveBeenCalledWith('/Users/alice/notes/plan #1.md');
  await openPinActions('plan #1.md');
  expect(screen.queryByRole('menuitem', { name: 'Edit' })).toBeNull();
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Remove pin' }));
  expect(api.deleteWorkspacePin).toHaveBeenCalledWith(1);
  await openActions('plan #1.md');
  await screen.findByRole('menuitem', { name: 'Pin' });
});

it('keeps unavailable pins removable and reports failed mutations', async () => {
  api.getWorkspacePins.mockResolvedValue({
    pins: [
      {
        id: 2,
        provider: 'workspace',
        ref: '/Users/alice/gone.md',
        name: 'Gone',
        available: false,
        is_dir: false,
      },
    ],
  });
  api.deleteWorkspacePin.mockRejectedValueOnce(new Error('Try again.'));
  render(Workspace);
  const pinned = await screen.findByRole('region', { name: 'Pinned files' });
  await fireEvent.click(within(pinned).getByRole('button', { name: /Pinned/ }));
  expect(within(pinned).queryByRole('button', { name: 'Gone' })).toBeNull();
  await openPinActions('Gone');
  expect(screen.queryByRole('menuitem', { name: 'Edit' })).toBeNull();
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Remove pin' }));
  await screen.findByText('Try again.');
  expect(within(pinned).getByText('Gone')).toBeTruthy();
  await openPinActions('Gone');
  expect(screen.queryByRole('menuitem', { name: 'Edit' })).toBeNull();
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Remove pin' }));
  await waitFor(() => expect(screen.queryByText('Gone')).toBeNull());
});

it('pins a Drive item with its provider metadata', async () => {
  api.getWorkspacePlaces.mockResolvedValue({
    places: [
      {
        ...home,
        writable: false,
        id: 'drive',
        kind: 'drive',
        label: 'Google Drive',
        view_root: null,
      },
    ],
    notes: [],
  });
  __history.reset('/istota/files?place=drive');
  const item = {
    id: 'drive_file_123',
    name: '<b>Budget</b>',
    mime_type: 'application/pdf',
    web_url: 'https://drive.google.com/file/d/drive_file_123',
    modified: null,
    size: null,
    is_folder: false,
  };
  api.getWorkspaceDriveListing.mockResolvedValue({ items: [item], next_page_token: null });
  api.putWorkspacePin.mockImplementation(async (body) => ({
    pin: { ...body, id: 3, available: true, is_dir: false },
  }));
  render(Workspace);
  await openActions('<b>Budget</b>');
  const providerLink = await screen.findByRole('menuitem', { name: 'Open in Google Drive' });
  expect(providerLink).toHaveAttribute('href', item.web_url);
  expect(providerLink).toHaveAttribute('target', '_blank');
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Pin' }));
  expect(api.putWorkspacePin).toHaveBeenCalledWith({
    provider: 'drive',
    ref: item.id,
    name: item.name,
    mime_type: item.mime_type,
    web_url: item.web_url,
  });
  const pinned = await screen.findByRole('region', { name: 'Pinned files' });
  await fireEvent.click(within(pinned).getByRole('button', { name: /Pinned/ }));
  const link = within(pinned).getByRole('link', { name: '<b>Budget</b>' });
  expect(link.querySelector('b')).toBeNull();
  expect(link).toHaveAttribute('rel', 'noopener noreferrer');
});

it('opens and pins a linked single file using its exact server path', async () => {
  const ref = '/linked/report.txt';
  api.getWorkspacePlaces.mockResolvedValue({
    places: [{ ...home, writable: false, id: 'linked:1', kind: 'linked', view_root: ref }],
    notes: [],
  });
  api.getWorkspaceListing.mockResolvedValue({
    place: 'linked:1',
    path: '',
    entries: [{ ...entry('report.txt'), view_path: ref }],
    truncated: false,
    skipped_names: 0,
  });
  api.putWorkspacePin.mockResolvedValue({
    pin: {
      id: 1,
      provider: 'workspace',
      ref,
      name: 'report.txt',
      available: true,
      is_dir: false,
    },
  });
  render(Workspace);
  await fireEvent.click(await screen.findByRole('button', { name: 'report.txt' }));
  expect(openFile).toHaveBeenCalledWith(ref);
  await openActions('report.txt');
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Pin' }));
  expect(api.putWorkspacePin).toHaveBeenCalledWith(expect.objectContaining({ ref }));
});

it('describes group access as depending on the shared room', async () => {
  api.getWorkspacePlaces.mockResolvedValue({
    places: [
      {
        ...home,
        id: 'group:team',
        kind: 'group',
        label: 'Team',
        reach: {
          ...home.reach,
          shared_member: 'conditional',
          note: 'Only when every reader belongs to this group.',
        },
      },
    ],
    notes: [],
  });
  render(Workspace);
  await screen.findByText('Depends on room');
  expect(screen.getByText('Only when every reader belongs to this group.')).toBeTruthy();
});

it('offers file downloads and keeps non-regular entries without actions', async () => {
  render(Workspace);
  await openActions('notes & drafts');
  expect(screen.queryByRole('menuitem', { name: 'Download' })).toBeNull();
  await fireEvent.keyDown(screen.getByRole('menuitem', { name: 'Pin' }), { key: 'Escape' });
  expect(screen.queryByRole('button', { name: 'Actions for outside' })).toBeNull();
  expect(screen.queryByRole('button', { name: 'Actions for socket' })).toBeNull();
  await fireEvent.click(screen.getByRole('link', { name: 'notes & drafts' }));
  await openActions('plan #1.md');
  const download = await screen.findByRole('menuitem', { name: 'Download' });
  expect(download).toHaveAttribute('download', 'plan #1.md');
  expect(download.getAttribute('href')).toContain(
    encodeURIComponent('/Users/alice/notes & drafts/plan #1.md'),
  );
});

function editorBox(): HTMLTextAreaElement {
  const box = document.querySelector('[role=dialog] textarea');
  if (!box) throw new Error('no editor open');
  return box as HTMLTextAreaElement;
}

it('lists the configuration files with their sizes and keeps a refused one read-only', async () => {
  render(Workspace);
  await openView('Configuration');
  const section = await screen.findByRole('region', { name: 'Configuration' });
  await within(section).findByText('USER.md');
  expect(within(section).getByText('2 KB')).toBeTruthy();
  const states = within(section).getAllByText('Not created yet');
  expect(states.length).toBe(2);
  for (const state of states) {
    expect(state).toHaveClass('badge');
    expect(state.closest('.badges')!.previousElementSibling).toHaveClass('name');
  }
  expect(within(section).queryByRole('button', { name: /^Edit / })).toBeNull();
  await openActions('TASKS.md');
  const refusedEdit = await screen.findByRole('menuitem', { name: 'Edit' });
  expect(refusedEdit).toHaveAttribute('data-disabled');
  await fireEvent.click(refusedEdit);
  expect(api.getWorkspaceConfigFile).not.toHaveBeenCalled();
  await fireEvent.keyDown(refusedEdit, { key: 'Escape' });
  expect(within(section).queryByText('notes')).toBeNull();
  await openView('Skill instructions');
  await openActions('skills/notes');
  expect(await screen.findByRole('menuitem', { name: 'Edit' })).not.toHaveAttribute(
    'data-disabled',
  );
});

it('opens skill instructions from the file menu', async () => {
  api.getWorkspaceConfigFile.mockResolvedValue({ content: '', revision: 'rev-0', exists: false });
  render(Workspace);
  await openView('Skill instructions');
  await openActions('skills/notes');
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
  await waitFor(() => expect(api.getWorkspaceConfigFile).toHaveBeenCalledWith('skills/notes'));
  await waitFor(() => editorBox());
});

it('edits CRON.md with the loaded revision and says when the jobs change', async () => {
  api.getWorkspaceConfigFile.mockResolvedValue({ content: '', revision: 'rev-0', exists: false });
  api.saveWorkspaceConfigFile.mockResolvedValue({ revision: 'rev-1', applies: 'next_sync' });
  render(Workspace);
  await openView('Configuration');
  await openActions('CRON.md');
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
  await waitFor(() => expect(api.getWorkspaceConfigFile).toHaveBeenCalledWith('CRON.md'));
  await waitFor(() => editorBox());
  await fireEvent.input(editorBox(), { target: { value: '# Jobs\n' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  await waitFor(() =>
    expect(api.saveWorkspaceConfigFile).toHaveBeenCalledWith('CRON.md', '# Jobs\n', 'rev-0'),
  );
  await screen.findByText('Saved. The jobs update at the next CRON.md sync.');
  await fireEvent.click(screen.getAllByRole('button', { name: 'Close' }).at(-1)!);
  // The list is refetched so a size or "not created yet" is current.
  await waitFor(() => expect(api.getWorkspaceConfigFiles).toHaveBeenCalledTimes(2));
});

it('keeps the text on a conflict and on validator errors, and lists the errors', async () => {
  api.getWorkspaceConfigFile.mockResolvedValue({
    content: 'old\n',
    revision: 'rev-0',
    exists: true,
  });
  api.saveWorkspaceConfigFile.mockRejectedValueOnce(
    new actualApi.TextFileInvalidError(['TOML error: expected a value']),
  );
  render(Workspace);
  await openView('Configuration');
  await openActions('HEARTBEAT.md');
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
  await waitFor(() => expect(editorBox().value).toBe('old\n'));
  await fireEvent.input(editorBox(), { target: { value: 'broken' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  const alert = await screen.findByRole('alert');
  expect(alert).toHaveTextContent('TOML error: expected a value');
  expect(editorBox().value).toBe('broken');

  api.saveWorkspaceConfigFile.mockRejectedValueOnce(new actualApi.TextFileConflictError());
  await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  await screen.findByText(/changed this file while you were editing/);
  expect(editorBox().value).toBe('broken');

  api.saveWorkspaceConfigFile.mockRejectedValueOnce(new actualApi.TextFileLockedError());
  await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  await screen.findByText(/being written right now/);
  expect(editorBox().value).toBe('broken');
});

it('reports a failed configuration list without hiding the places', async () => {
  api.getWorkspaceConfigFiles.mockRejectedValue(new Error('network'));
  render(Workspace);
  await openView('Configuration');
  await screen.findByText('Could not load your configuration files.');
  await openView('Rooms');
  expect(screen.getByRole('link', { name: 'Project room' })).toBeTruthy();
});

it('sorts folders first, toggles date order and remembers it', async () => {
  api.getWorkspaceListing.mockResolvedValue({
    place: 'home',
    path: '',
    entries: [
      { ...entry('z.txt'), modified: 100 },
      { ...entry('a.txt'), modified: 200 },
      entry('Folder', 'dir'),
    ],
    truncated: false,
    skipped_names: 0,
  });
  const { unmount } = render(Workspace);
  const table = await screen.findByRole('table', { name: 'Files' });
  const names = () =>
    within(table)
      .getAllByRole('row')
      .slice(1)
      .map((row) => row.textContent);
  expect(names()[0]).toContain('Folder');
  expect(names()[1]).toContain('a.txt');
  await fireEvent.click(screen.getByRole('button', { name: 'Sort by modified' }));
  expect(names()[1]).toContain('a.txt');
  await fireEvent.click(
    screen.getByRole('button', { name: 'Sorted by modified, descending. Reverse the order' }),
  );
  expect(names()[1]).toContain('z.txt');
  unmount();
  render(Workspace);
  const restored = await screen.findByRole('table', { name: 'Files' });
  expect(within(restored).getAllByRole('row')[2]).toHaveTextContent('z.txt');
  expect(
    screen
      .getByRole('button', { name: 'Sorted by modified, ascending. Reverse the order' })
      .closest('th'),
  ).toHaveAttribute('aria-sort', 'ascending');
});

it('selects only visible files and confirms deletion, retaining failed items', async () => {
  api.getWorkspaceListing.mockResolvedValue({
    place: 'home',
    path: '',
    entries: [entry('a.txt'), entry('b.txt'), entry('.hidden', 'file', true)],
    truncated: false,
    skipped_names: 0,
  });
  api.deleteWorkspaceEntry = vi
    .fn()
    .mockResolvedValueOnce({ status: 'ok' })
    .mockRejectedValueOnce(new Error('Permission denied.'));
  render(Workspace);
  await fireEvent.click(await screen.findByRole('checkbox', { name: 'Select all visible items' }));
  await fireEvent.click(screen.getByRole('button', { name: 'Delete selected' }));
  expect(api.deleteWorkspaceEntry).not.toHaveBeenCalled();
  await fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }));
  await waitFor(() => expect(api.deleteWorkspaceEntry).toHaveBeenCalledTimes(2));
  expect(api.deleteWorkspaceEntry).toHaveBeenNthCalledWith(1, 'home', '', 'a.txt');
  expect(api.deleteWorkspaceEntry).toHaveBeenNthCalledWith(2, 'home', '', 'b.txt');
  await waitFor(() => expect(screen.queryByRole('button', { name: 'a.txt' })).toBeNull());
  expect(screen.getByRole('checkbox', { name: 'Select b.txt' })).toBeChecked();
  expect(screen.getByRole('alert')).toHaveTextContent('b.txt: Permission denied.');
});

it('clears selection when filtering and never exposes deletion in shared places', async () => {
  api.getWorkspaceListing.mockImplementation(async (place) => ({
    place,
    path: '',
    entries: [entry('a.txt'), entry('b.txt')],
    truncated: false,
    skipped_names: 0,
  }));
  render(Workspace);
  await fireEvent.click(await screen.findByRole('checkbox', { name: 'Select a.txt' }));
  await fireEvent.input(screen.getByRole('textbox', { name: 'Filter files' }), {
    target: { value: 'b.txt' },
  });
  expect(screen.queryByRole('button', { name: 'a.txt' })).toBeNull();
  expect(screen.getByRole('button', { name: 'Delete selected' })).toBeDisabled();
  await openView('Rooms');
  await fireEvent.click(screen.getByRole('link', { name: 'Project room' }));
  await screen.findByRole('button', { name: 'a.txt' });
  expect(screen.queryByRole('button', { name: 'Delete selected' })).toBeNull();
  // Selecting only feeds Delete, so there is nothing to select where nothing can be deleted.
  expect(screen.queryByRole('checkbox', { name: /^Select / })).toBeNull();
});

it('cancels deletion without a request and clears selection on navigation', async () => {
  api.deleteWorkspaceEntry = vi.fn();
  render(Workspace);
  await fireEvent.click(await screen.findByRole('checkbox', { name: 'Select notes & drafts' }));
  await fireEvent.click(screen.getByRole('button', { name: 'Delete selected' }));
  await fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Cancel' }));
  expect(api.deleteWorkspaceEntry).not.toHaveBeenCalled();
  await fireEvent.click(screen.getByRole('link', { name: 'notes & drafts' }));
  await screen.findByRole('button', { name: 'plan #1.md' });
  expect(screen.getByRole('checkbox', { name: 'Select plan #1.md' })).not.toBeChecked();
  expect(screen.getByRole('button', { name: 'Delete selected' })).toBeDisabled();
});

it('browses Nextcloud folders and previews files in the workspace viewer', async () => {
  api.getWorkspacePlaces.mockResolvedValue({
    places: [
      {
        ...home,
        writable: false,
        id: 'nextcloud',
        kind: 'nextcloud',
        label: 'Nextcloud',
        view_root: null,
      },
    ],
    notes: [],
  });
  api.getWorkspaceListing.mockImplementation(async (place, path) => ({
    place,
    path,
    truncated: false,
    skipped_names: 0,
    entries: path
      ? [{ ...entry('report.pdf'), nextcloud_url: 'https://cloud.example.com/index.php/f/11' }]
      : [entry('Notes & plans', 'dir')],
  }));
  render(Workspace);
  await fireEvent.click(await screen.findByRole('link', { name: 'Notes & plans' }));
  expect(api.getWorkspaceListing).toHaveBeenLastCalledWith('nextcloud', 'Notes & plans');
  await fireEvent.click(await screen.findByRole('button', { name: 'report.pdf' }));
  expect(openFile).toHaveBeenCalledWith('Notes & plans/report.pdf', {
    kind: 'nextcloud',
    webUrl: 'https://cloud.example.com/index.php/f/11',
  });
  expect(screen.queryByRole('link', { name: 'report.pdf' })).toBeNull();
  expect(screen.queryByRole('button', { name: 'Upload' })).toBeNull();
  api.nextcloudFileUrl.mockReturnValue('/istota/api/workspace/nextcloud/file?path=x');
  await openActions('report.pdf');
  expect(await screen.findByRole('menuitem', { name: 'Open in Nextcloud' })).toBeTruthy();
  expect(screen.getByRole('menuitem', { name: 'Download' })).toBeTruthy();
  expect(api.nextcloudFileUrl).toHaveBeenCalledWith('Notes & plans/report.pdf');
});

it('links to Connections when Nextcloud needs reconnecting', async () => {
  api.getWorkspacePlaces.mockResolvedValue({
    places: [
      {
        ...home,
        writable: false,
        id: 'nextcloud',
        kind: 'nextcloud',
        label: 'Nextcloud',
        view_root: null,
      },
    ],
    notes: [],
  });
  api.getWorkspaceListing.mockRejectedValue(new Error('Reconnect in Settings.'));
  render(Workspace);
  expect(await screen.findByRole('link', { name: 'Connections' })).toHaveAttribute(
    'href',
    '/settings/connections',
  );
});

it('says plainly, outside any disclosure, that only the user sees the Nextcloud view', async () => {
  const note =
    'Only you can see this view. It uses your personal Nextcloud connection, which tasks never use. Istota’s Nextcloud skill uses the bot’s own account instead. To work on a file with Istota, put a copy in My files.';
  api.getWorkspacePlaces.mockResolvedValue({
    places: [
      {
        ...home,
        writable: false,
        id: 'nextcloud',
        kind: 'nextcloud',
        label: 'Nextcloud',
        view_root: null,
        reach: { private: 'none', shared_member: 'none', restricted: 'none', note },
      },
    ],
    notes: ['Files are stored in your Nextcloud at cloud.example.com.'],
  });
  const { container } = render(Workspace);
  const notice = await screen.findByText(note);
  expect(notice.closest('details')).toBeNull();
  expect(notice).toBeVisible();
  expect(container.querySelector('details')).toBeNull();
  expect(screen.queryByText('How Istota reaches your files')).toBeNull();
  const toolbar = container.querySelector('.folder-toolbar')!;
  expect(toolbar).toHaveTextContent('Only you');
  expect(toolbar.querySelector('.lucide-bot-off')).not.toBeNull();
  expect(screen.queryByText('No access')).toBeNull();
  expect(screen.queryByText('Private room')).toBeNull();
  expect(screen.queryByText('Files are stored in your Nextcloud at cloud.example.com.')).toBeNull();
});

it('puts the bot section immediately after Pinned and opens only it by default', async () => {
  api.getWorkspacePlaces.mockResolvedValue({
    places: [
      home,
      room,
      { ...home, writable: false, id: 'linked:1', kind: 'linked', label: 'Shared folder' },
      { ...home, id: 'group:team', kind: 'group', label: 'Team folder' },
      {
        ...home,
        writable: false,
        id: 'nextcloud',
        kind: 'nextcloud',
        label: 'Nextcloud',
        view_root: null,
      },
    ],
    notes: [],
  });
  api.getWorkspacePins.mockResolvedValue({
    pins: [
      {
        id: 1,
        provider: 'workspace',
        ref: '/Users/alice/plan.md',
        name: 'Pinned plan',
        available: true,
        is_dir: false,
      },
    ],
  });
  render(Workspace);
  const sidebar = await screen.findByRole('complementary');
  await within(sidebar).findByRole('link', { name: 'My files' });
  const headings = Array.from(sidebar.querySelectorAll('.cat-label-text')).map(
    (el) => el.textContent,
  );
  expect(headings).toEqual(['Pinned', 'Istota', 'Linked folders', 'Connections']);
  for (const shown of ['Rooms', 'Groups', 'Configuration', 'Skill instructions']) {
    expect(within(sidebar).getByRole('link', { name: shown })).toBeTruthy();
  }
  for (const hidden of [
    'Pinned plan',
    'USER.md',
    'Shared folder',
    'Project room',
    'Team folder',
    'Nextcloud',
  ]) {
    expect(within(sidebar).queryByText(hidden)).toBeNull();
  }
  for (const [group, item] of [
    ['Pinned', 'Pinned plan'],
    ['Linked folders', 'Shared folder'],
    ['Connections', 'Nextcloud'],
  ]) {
    await fireEvent.click(within(sidebar).getByRole('button', { name: new RegExp(group) }));
    expect(within(sidebar).getByText(item)).toBeTruthy();
  }
  await fireEvent.click(within(sidebar).getByRole('button', { name: /Istota/ }));
  expect(within(sidebar).queryByRole('link', { name: 'My files' })).toBeNull();
});

async function openPinActions(name: string) {
  const pinned = await screen.findByRole('region', { name: 'Pinned files' });
  await fireEvent.keyDown(within(pinned).getByRole('button', { name: `Actions for ${name}` }), {
    key: 'Enter',
  });
}

it.each(['USER.md', 'skills/notes'])(
  'edits pinned %s through its exact config reference',
  async (name) => {
    const file = configFiles.find((file) => file.name === name)!;
    api.getWorkspacePins.mockResolvedValue({
      pins: [
        {
          id: 10,
          provider: 'workspace',
          ref: file.view_path,
          name: 'My instructions',
          available: true,
          is_dir: false,
          mime_type: null,
          web_url: null,
        },
      ],
    });
    api.getWorkspaceConfigFile.mockResolvedValue({
      content: 'Original',
      revision: 'r1',
      exists: true,
    });
    api.saveWorkspaceConfigFile.mockResolvedValue({ revision: 'r2' });
    render(Workspace);
    await openSection('Pinned');
    await openPinActions('My instructions');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
    await waitFor(() => expect(api.getWorkspaceConfigFile).toHaveBeenCalledWith(name));
    await waitFor(() => expect(editorBox().value).toBe('Original'));
    await fireEvent.input(editorBox(), { target: { value: 'Updated' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(api.saveWorkspaceConfigFile).toHaveBeenCalledWith(name, 'Updated', 'r1'),
    );
  },
);

it.each([
  { ref: '/Users/alice/notes/USER.md', available: true, is_dir: false },
  { ref: '/Users/bob/Helper/config/USER.md', available: true, is_dir: false },
  { ref: '/Users/alice/Helper/config/USER.md', available: false, is_dir: false },
  { ref: '/Users/alice/Helper/config/USER.md', available: true, is_dir: true },
  { ref: '/Users/alice/Helper/config/TASKS.md', available: true, is_dir: false },
])('does not offer editing for an ineligible pin: %j', async (pin) => {
  api.getWorkspacePins.mockResolvedValue({
    pins: [
      {
        id: 10,
        provider: 'workspace',
        name: 'USER.md',
        mime_type: null,
        web_url: null,
        ...pin,
      },
    ],
  });
  render(Workspace);
  await openSection('Pinned');
  await openPinActions('USER.md');
  expect(screen.queryByRole('menuitem', { name: 'Edit' })).toBeNull();
  expect(screen.getByRole('menuitem', { name: 'Remove pin' })).toBeTruthy();
});

it.each(['USER.md', 'skills/notes'])('reveals %s in its containing folder', async (name) => {
  api.getWorkspaceConfigFiles.mockResolvedValue({
    files: configFiles.map((file) => ({ ...file, exists: true })),
  });
  render(Workspace);
  await openView(name.startsWith('skills/') ? 'Skill instructions' : 'Configuration');
  await openActions(name);
  const reveal = await screen.findByRole('menuitem', { name: 'Reveal' });
  const path = name.startsWith('skills/') ? 'Helper/config/skills' : 'Helper/config';
  expect(reveal).toHaveAttribute('href', `/files?place=home&path=${encodeURIComponent(path)}`);
  await fireEvent.click(reveal);
  await waitFor(() => expect(api.getWorkspaceListing).toHaveBeenLastCalledWith('home', path));
});

it('reveals a pinned file in the closest accessible place', async () => {
  api.getWorkspacePlaces.mockResolvedValue({
    places: [home, { ...room, view_root: '/Channels/sample' }],
    notes: [],
  });
  api.getWorkspacePins.mockResolvedValue({
    pins: [
      {
        id: 10,
        provider: 'workspace',
        ref: '/Channels/sample/plans & notes/plan.md',
        name: 'Plan',
        available: true,
        is_dir: false,
      },
    ],
  });
  render(Workspace);
  await openSection('Pinned');
  await openPinActions('Plan');
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Reveal' }));
  await waitFor(() =>
    expect(api.getWorkspaceListing).toHaveBeenLastCalledWith('room:sample', 'plans & notes'),
  );
});

it('remembers expanded and collapsed sidebar groups after returning to Files', async () => {
  const first = render(Workspace);
  await openSection('Istota');
  await openSection('Pinned');
  first.unmount();
  render(Workspace);
  const sidebar = await screen.findByRole('complementary');
  await within(sidebar).findByText('Pin a file or folder to keep it here.');
  expect(within(sidebar).queryByRole('link', { name: 'My files' })).toBeNull();
  expect(within(sidebar).queryByRole('link', { name: 'Rooms' })).toBeNull();
});

it('reveals a Drive pin using its current parent and keeps lookup errors visible', async () => {
  api.getWorkspacePlaces.mockResolvedValue({
    places: [
      home,
      {
        ...home,
        writable: false,
        id: 'drive',
        kind: 'drive',
        label: 'Google Drive',
        view_root: null,
      },
    ],
    notes: [],
  });
  api.getWorkspacePins.mockResolvedValue({
    pins: [
      {
        id: 11,
        provider: 'drive',
        ref: 'file_123456',
        name: 'Report',
        available: true,
        is_dir: false,
      },
    ],
  });
  api.getWorkspaceDriveParent.mockRejectedValueOnce(new Error('Containing folder is unavailable.'));
  api.getWorkspaceDriveParent.mockResolvedValue({ folder: 'folder_12345' });
  api.getWorkspaceDriveListing.mockResolvedValue({ items: [], next_page_token: null });
  render(Workspace);
  await openSection('Pinned');
  await openPinActions('Report');
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Reveal' }));
  await screen.findByText('Containing folder is unavailable.');
  await openPinActions('Report');
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Reveal' }));
  await waitFor(() => expect(api.getWorkspaceDriveListing).toHaveBeenCalledWith('folder_12345'));
  expect(api.getWorkspaceDriveParent).toHaveBeenCalledWith('file_123456');
});

it('uses default section state for an invalid saved preference', async () => {
  localStorage.setItem('workspace:section:home', JSON.stringify('closed'));
  render(Workspace);
  const sidebar = await screen.findByRole('complementary');
  await within(sidebar).findByRole('link', { name: 'My files' });
});

const markedPins = [
  {
    id: 20,
    provider: 'workspace',
    ref: '/Users/alice/plan.md',
    name: 'Home plan',
    available: true,
    is_dir: false,
  },
  {
    id: 21,
    provider: 'workspace',
    ref: '/Users/alice/gone.md',
    name: 'Gone plan',
    available: false,
    is_dir: false,
  },
  {
    id: 22,
    provider: 'drive',
    ref: 'file_123456',
    name: 'Drive report',
    available: true,
    is_dir: false,
    web_url: 'https://drive.google.com/file/d/file_123456',
  },
  {
    id: 23,
    provider: 'drive',
    ref: 'file_654321',
    name: 'Drive notes',
    available: true,
    is_dir: false,
    web_url: null,
  },
  {
    id: 24,
    provider: 'workspace',
    ref: '/Channels/sample/agenda.md',
    name: 'Room agenda',
    available: true,
    is_dir: false,
  },
];

it('marks available pins whose place a task can reach', async () => {
  api.getWorkspacePlaces.mockResolvedValue({ places: [home, room, drivePlace], notes: [] });
  api.getWorkspacePins.mockResolvedValue({ pins: markedPins });
  render(Workspace);
  await openSection('Pinned');
  const pinned = await screen.findByRole('region', { name: 'Pinned files' });
  const homePin = await within(pinned).findByRole('button', { name: 'Home plan' });
  expect(homePin).toHaveAccessibleName('Home plan');
  expect(homePin).toHaveAccessibleDescription('Istota can read and change these files');
  const drivePin = within(pinned).getByRole('link', { name: 'Drive report' });
  expect(drivePin).toHaveAccessibleDescription('Istota reaches this through a skill');
  const gone = within(pinned).getByText('Gone plan').closest('.pin-row')!;
  expect(gone.querySelector('.task-reach')).toBeNull();
  expect(gone.querySelector('[aria-describedby]')).toBeNull();
  // No link to carry the description, so no icon either.
  const noLink = within(pinned).getByText('Drive notes').closest('.pin-row')!;
  expect(noLink.querySelector('.task-reach')).toBeNull();
  expect(within(pinned).getByRole('button', { name: 'Room agenda' })).toHaveAccessibleDescription(
    'Istota can read and change these files, in this room only',
  );
});

it('leaves a Drive pin unmarked when no Drive place is listed', async () => {
  api.getWorkspacePins.mockResolvedValue({ pins: markedPins });
  render(Workspace);
  await openSection('Pinned');
  const pinned = await screen.findByRole('region', { name: 'Pinned files' });
  const drivePin = await within(pinned).findByRole('link', { name: 'Drive report' });
  expect(drivePin).not.toHaveAttribute('aria-describedby');
  expect(drivePin.querySelector('.task-reach')).toBeNull();
  expect(within(pinned).getByRole('button', { name: 'Home plan' })).toHaveAttribute(
    'aria-describedby',
    'task-reach-pin-20',
  );
});

it('says the configuration files are read as instructions', async () => {
  render(Workspace);
  await openView('Configuration');
  const section = await screen.findByRole('region', { name: 'Configuration' });
  await within(section).findByText('USER.md');
  expect(within(section).getByText('Istota reads these as instructions.')).toBeTruthy();
});

it('links a group folder to its notebook and members without adding links to personal files', async () => {
  const group: WorkspacePlace = {
    ...home,
    id: 'group:team.one',
    kind: 'group',
    label: 'Team',
    view_root: '/Groups/team.one',
  };
  api.getWorkspacePlaces.mockResolvedValue({ places: [home, group], notes: [] });
  __history.reset('/files?place=group%3Ateam.one&path=memories');
  render(Workspace);
  expect(await screen.findByRole('link', { name: 'Group overview' })).toHaveAttribute(
    'href',
    '/groups?group=team.one',
  );
  await fireEvent.click(screen.getByRole('link', { name: 'My files' }));
  await waitFor(() => expect(screen.queryByRole('link', { name: 'Group overview' })).toBeNull());
});

it('edits a text file in My files from its row and saves it', async () => {
  api.getWorkspaceTextFile.mockResolvedValue({
    content: 'plan\n',
    revision: 'rev-0',
    exists: true,
  });
  api.saveWorkspaceTextFile.mockResolvedValue({ revision: 'rev-1' });
  render(Workspace);
  await fireEvent.click(await screen.findByRole('link', { name: 'notes & drafts' }));
  await openActions('plan #1.md');
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
  await waitFor(() => expect(editorBox().value).toBe('plan\n'));
  expect(api.getWorkspaceTextFile).toHaveBeenCalledWith('home', 'notes & drafts', 'plan #1.md');
  await fireEvent.input(editorBox(), { target: { value: 'plan\nmore\n' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  await screen.findByText('Saved.');
  expect(api.saveWorkspaceTextFile).toHaveBeenCalledWith(
    'home',
    'notes & drafts',
    'plan #1.md',
    'plan\nmore\n',
    'rev-0',
  );
  const loads = api.getWorkspaceListing.mock.calls.length;
  await fireEvent.click(screen.getAllByRole('button', { name: 'Close' }).at(-1)!);
  await waitFor(() => expect(api.getWorkspaceListing.mock.calls.length).toBe(loads + 1));
});

it('keeps the folder on screen while closing the editor refreshes it', async () => {
  api.getWorkspaceTextFile.mockResolvedValue({
    content: 'plan\n',
    revision: 'rev-0',
    exists: true,
  });
  render(Workspace);
  await fireEvent.click(await screen.findByRole('link', { name: 'notes & drafts' }));
  await openActions('plan #1.md');
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
  await waitFor(() => expect(editorBox().value).toBe('plan\n'));
  let finish!: (value: unknown) => void;
  api.getWorkspaceListing.mockReturnValueOnce(new Promise((resolve) => (finish = resolve)));
  const loads = api.getWorkspaceListing.mock.calls.length;
  await fireEvent.click(screen.getAllByRole('button', { name: 'Close' }).at(-1)!);
  await waitFor(() => expect(api.getWorkspaceListing.mock.calls.length).toBe(loads + 1));
  expect(screen.queryByText('Loading folder…')).toBeNull();
  expect(screen.getByText('plan #1.md')).toBeInTheDocument();
  finish({
    place: 'home',
    path: 'notes & drafts',
    entries: [entry('plan #1.md'), entry('later.md')],
    truncated: false,
    skipped_names: 0,
  });
  expect(await screen.findByText('later.md')).toBeInTheDocument();
});

it('keeps the folder when the refresh after closing the editor fails', async () => {
  api.getWorkspaceTextFile.mockResolvedValue({
    content: 'plan\n',
    revision: 'rev-0',
    exists: true,
  });
  render(Workspace);
  await fireEvent.click(await screen.findByRole('link', { name: 'notes & drafts' }));
  await openActions('plan #1.md');
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
  await waitFor(() => expect(editorBox().value).toBe('plan\n'));
  api.getWorkspaceListing.mockRejectedValueOnce(new Error('Folder not found.'));
  const loads = api.getWorkspaceListing.mock.calls.length;
  await fireEvent.click(screen.getAllByRole('button', { name: 'Close' }).at(-1)!);
  await waitFor(() => expect(api.getWorkspaceListing.mock.calls.length).toBe(loads + 1));
  await waitFor(() => expect(document.querySelector('.center-msg.error')).toBeNull());
  expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
  expect(screen.getByText('plan #1.md')).toBeInTheDocument();
});

it("shows the server's refusal when a file is not text", async () => {
  api.getWorkspaceTextFile.mockRejectedValue(new Error('Only text files can be edited here.'));
  render(Workspace);
  await fireEvent.click(await screen.findByRole('link', { name: 'notes & drafts' }));
  await openActions('plan #1.md');
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
  await screen.findByText('Only text files can be edited here.');
  expect(document.querySelector('[role=dialog] textarea')).toBeNull();
});

it('offers Edit only for files in My files that may be text', async () => {
  api.getWorkspaceListing.mockImplementation(async (place, path) => ({
    place,
    path,
    entries: [entry('photo.jpg'), { ...entry('huge.log'), size: 2_000_000 }, entry('notes.txt')],
    truncated: false,
    skipped_names: 0,
  }));
  render(Workspace);
  await openActions('photo.jpg');
  expect(screen.queryByRole('menuitem', { name: 'Edit' })).toBeNull();
  await fireEvent.keyDown(await screen.findByRole('menuitem', { name: 'Download' }), {
    key: 'Escape',
  });
  await openActions('huge.log');
  expect(screen.queryByRole('menuitem', { name: 'Edit' })).toBeNull();
  await fireEvent.keyDown(await screen.findByRole('menuitem', { name: 'Download' }), {
    key: 'Escape',
  });
  await openActions('notes.txt');
  expect(await screen.findByRole('menuitem', { name: 'Edit' })).toBeTruthy();
  await fireEvent.keyDown(screen.getByRole('menuitem', { name: 'Edit' }), { key: 'Escape' });

  __history.reset('/istota/files?place=room%3Asample');
  cleanup();
  render(Workspace);
  await openActions('notes.txt');
  await screen.findByRole('menuitem', { name: 'Download' });
  expect(screen.queryByRole('menuitem', { name: 'Edit' })).toBeNull();
});

it('opens a config file found in the listing in its own editor', async () => {
  api.getWorkspaceConfigFile.mockResolvedValue({ content: '', revision: 'rev-0', exists: false });
  api.getWorkspaceListing.mockImplementation(async (place, path) => ({
    place,
    path,
    entries: [entry('CRON.md')],
    truncated: false,
    skipped_names: 0,
  }));
  __history.reset('/istota/files?place=home&path=Helper%2Fconfig');
  render(Workspace);
  await openActions('CRON.md');
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
  await waitFor(() => expect(api.getWorkspaceConfigFile).toHaveBeenCalledWith('CRON.md'));
  expect(api.getWorkspaceTextFile).not.toHaveBeenCalled();
});

it('starts another folder at the top of the pane', async () => {
  render(Workspace);
  const folder = await screen.findByRole('link', { name: 'notes & drafts' });
  const pane = document.querySelector('.shell-main') as HTMLElement;
  pane.scrollTop = 400;
  await fireEvent.click(folder);
  await screen.findByRole('button', { name: 'plan #1.md' });
  expect(pane.scrollTop).toBe(0);
});
