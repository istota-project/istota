import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { __history } from '../../../vitest-stubs/app-navigation';
import type { WorkspacePlace, WorkspaceRecent } from '$lib/api';
import Files from './+page.svelte';

const api = vi.hoisted(() => ({}) as ApiDouble);
const openFile = vi.hoisted(() => vi.fn());
const notifyError = vi.hoisted(() => vi.fn());
vi.mock('$lib/fileViewer/store.svelte', () => ({ viewer: { openFile } }));
vi.mock('$lib/api', () => api);
vi.mock('$lib/userContext', () => ({
  getCurrentUser: () => ({ user: { username: 'alice', bot_name: 'Helper' } }),
}));
vi.mock('@minot/ui/stores/notices', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  notifyError,
}));
await fillApiDouble(api);

const home: WorkspacePlace = {
  id: 'home',
  kind: 'home',
  label: 'My files',
  browsable: true,
  writable: true,
  view_root: '/Users/alice',
  reach: { private: 'rw', shared_member: 'rw', restricted: 'none', note: null },
};
const recent: WorkspaceRecent = {
  status: 'ready',
  files: [
    {
      path: 'notes/trips/plan.md',
      view_path: '/Users/alice/notes/trips/plan.md',
      size: 12,
      changed: new Date(Date.now() - 5 * 60_000).toISOString(),
    },
    {
      path: 'report.pdf',
      view_path: '/Users/alice/report.pdf',
      size: 12,
      changed: '2026-01-01T00:00:00Z',
    },
  ],
};

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  __history.reset('/istota/files');
  api.getWorkspacePins.mockResolvedValue({ pins: [] });
  api.getWorkspaceConfigFiles.mockResolvedValue({ files: [] });
  api.getWorkspacePlaces.mockResolvedValue({ places: [home], notes: [] });
  api.getWorkspaceRecent.mockResolvedValue(recent);
  api.getWorkspaceListing.mockImplementation(async (place, path) => ({
    place,
    path,
    entries: [],
    truncated: false,
    skipped_names: 0,
  }));
});
afterEach(cleanup);

async function openRecent() {
  render(Files);
  const section = await screen.findByRole('region', { name: 'Helper' });
  await fireEvent.click(within(section).getByRole('link', { name: 'Recent' }));
  return screen.findByRole('region', { name: 'Recent' });
}

it('sits right under My files and is read only when it opens', async () => {
  render(Files);
  const section = await screen.findByRole('region', { name: 'Helper' });
  const links = within(section).getAllByRole('link');
  expect(links[0]).toHaveAccessibleName('My files');
  expect(links[1]).toHaveAccessibleName('Recent');
  expect(links[1]).toHaveAttribute('href', '/files?view=recent');
  expect(api.getWorkspaceRecent).not.toHaveBeenCalled();
  await fireEvent.click(links[1]);
  await waitFor(() => expect(api.getWorkspaceRecent).toHaveBeenCalledTimes(1));
});

it('lists each file with its folder, and opens and reveals it', async () => {
  const view = await openRecent();
  const row = (await within(view).findByRole('button', { name: 'plan.md' })).closest('li')!;
  expect(within(row).getByText('notes / trips')).toBeTruthy();
  expect(within(row).getByText('5m ago')).toBeTruthy();
  await fireEvent.click(within(row).getByRole('button', { name: 'plan.md' }));
  expect(openFile).toHaveBeenCalledWith('/Users/alice/notes/trips/plan.md');
  await fireEvent.click(within(row).getByRole('button', { name: /Actions for/ }));
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Reveal' }));
  await waitFor(() => expect(api.getWorkspaceListing).toHaveBeenCalledWith('home', 'notes/trips'));
});

it('says when the list is not complete yet, is off, or could not be read', async () => {
  api.getWorkspaceRecent.mockResolvedValueOnce({ ...recent, status: 'indexing' });
  let view = await openRecent();
  expect(await within(view).findByText(/still going through your files/)).toBeTruthy();
  cleanup();
  __history.reset('/istota/files');
  api.getWorkspaceRecent.mockResolvedValueOnce({ status: 'off', files: [] });
  view = await openRecent();
  expect(await within(view).findByText(/turned off on this server/)).toBeTruthy();
  cleanup();
  __history.reset('/istota/files');
  api.getWorkspaceRecent.mockRejectedValueOnce(new Error('down'));
  view = await openRecent();
  await fireEvent.click(await within(view).findByRole('button', { name: 'Retry' }));
  expect(await within(view).findByRole('button', { name: 'plan.md' })).toBeTruthy();
});

it('says so when opening it again fails, and keeps the rows', async () => {
  const view = await openRecent();
  await within(view).findByRole('button', { name: 'plan.md' });
  const section = screen.getByRole('region', { name: 'Helper' });
  await fireEvent.click(within(section).getByRole('link', { name: 'My files' }));
  api.getWorkspaceRecent.mockRejectedValueOnce(new Error('down'));
  await fireEvent.click(within(section).getByRole('link', { name: 'Recent' }));
  await waitFor(() => expect(notifyError).toHaveBeenCalled());
  expect(await screen.findByRole('button', { name: 'plan.md' })).toBeTruthy();
});

describe('while it stays open', () => {
  beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }));
  afterEach(() => vi.useRealTimers());

  it('drops a deleted file by itself, and a failed refresh changes nothing', async () => {
    const view = await openRecent();
    await within(view).findByRole('button', { name: 'plan.md' });
    api.getWorkspaceRecent.mockRejectedValueOnce(new Error('down'));
    await vi.advanceTimersByTimeAsync(30_000);
    expect(api.getWorkspaceRecent).toHaveBeenCalledTimes(2);
    expect(within(view).getByRole('button', { name: 'plan.md' })).toBeTruthy();
    expect(notifyError).not.toHaveBeenCalled();
    api.getWorkspaceRecent.mockResolvedValue({ ...recent, files: recent.files.slice(1) });
    await vi.advanceTimersByTimeAsync(30_000);
    await waitFor(() => expect(within(view).queryByRole('button', { name: 'plan.md' })).toBeNull());
    expect(within(view).getByRole('button', { name: 'report.pdf' })).toBeTruthy();
  });

  it('leaves a slow first read to report its own failure', async () => {
    let fail = (_: Error) => {};
    api.getWorkspaceRecent.mockReturnValueOnce(new Promise((_, reject) => (fail = reject)));
    const view = await openRecent();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(api.getWorkspaceRecent).toHaveBeenCalledTimes(1);
    fail(new Error('down'));
    expect(await within(view).findByRole('button', { name: 'Retry' })).toBeTruthy();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(await within(view).findByRole('button', { name: 'plan.md' })).toBeTruthy();
  });

  it('is not read while another view is open', async () => {
    render(Files);
    await screen.findByRole('region', { name: 'Helper' });
    await vi.advanceTimersByTimeAsync(60_000);
    expect(api.getWorkspaceRecent).not.toHaveBeenCalled();
  });
});
