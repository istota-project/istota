/**
 * The Relics view of Files: what a row says and offers in each of its states,
 * removing a relic and a device, and what it shows when there is nothing.
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { Relic, RelicDevice, RelicReader, RelicShare, SharedRelic } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
const notices = vi.hoisted(() => ({ notifyError: vi.fn(), notifySuccess: vi.fn() }));
vi.mock('@minot/ui/stores/notices', async (original) => ({
  ...(await original<typeof import('@minot/ui/stores/notices')>()),
  ...notices,
}));

import RelicIndex from './RelicIndex.svelte';

function show(onAuthLost = () => {}) {
  render(RelicIndex, {
    props: {
      label: 'Relics',
      botName: 'Octo',
      revealSource: (path: string) => ({ label: 'Reveal', href: `/files/${path}` }),
      onAuthLost,
    },
  });
}

function device(id: number, label = 'Safari on iPhone'): RelicDevice {
  return { id, label, added_at: '2026-12-01T10:00:00Z', last_used_at: null };
}

function relic(more: Partial<Relic> = {}): Relic {
  return {
    id: '0123456789abcdef',
    name: 'trip-plan',
    title: 'Trip plan',
    address: '/istota/relics/0123456789abcdef/',
    source_path: 'trips/plan.html',
    saved_at: '2026-12-20T10:00:00Z',
    missing: false,
    devices: [],
    share: null,
    ...more,
  };
}

function lists(...relics: Relic[]) {
  api.getRelics.mockResolvedValue({ relics, shared_with_you: [], max_devices: 10 });
}

const CHORES: SharedRelic = {
  id: 'a'.repeat(16),
  title: 'Chores',
  address: `/istota/relics/${'a'.repeat(16)}/`,
  owner: { user_id: 'erin', display_name: 'Erin' },
  expires_at: '2027-01-26T10:00:00Z',
};

function shares(own: Relic[], ...shared: SharedRelic[]) {
  api.getRelics.mockResolvedValue({ relics: own, shared_with_you: shared, max_devices: 10 });
}

function failure(status: number) {
  return Object.assign(new Error('refused'), { status });
}

const row = (name: string) => screen.findByRole('listitem', { name });

async function menu(title: string) {
  await fireEvent.click(await screen.findByRole('button', { name: `Actions for ${title}` }));
  return within(await screen.findByRole('menu'));
}

const labels = (items: ReturnType<typeof within>) =>
  items.getAllByRole('menuitem').map((item: HTMLElement) => item.textContent?.trim());

async function chooseRemove(title: string) {
  await fireEvent.click((await menu(title)).getByRole('menuitem', { name: 'Remove' }));
  return within(await screen.findByRole('dialog'));
}

beforeEach(() => {
  lists(relic());
  api.removeRelic.mockResolvedValue(undefined);
  api.removeRelicDevice.mockResolvedValue(undefined);
  api.unshareRelic.mockResolvedValue(undefined);
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

it('links each relic to its own address with a full page load', async () => {
  show();
  const link = await screen.findByRole('link', { name: 'Trip plan' });
  expect(link).toHaveAttribute('href', '/istota/relics/0123456789abcdef/');
  // The app's router has no page there.
  expect(link).toHaveAttribute('data-sveltekit-reload');
  expect(labels(await menu('Trip plan'))).toEqual([
    'Open',
    'Share',
    'Devices',
    'Reveal source file',
    'Remove',
  ]);
  expect(screen.getByRole('menuitem', { name: 'Reveal source file' })).toHaveAttribute(
    'href',
    '/files/trips/plan.html',
  );
});

it('says what relics are and how to get one while there are none', async () => {
  lists();
  show();
  expect(await screen.findByRole('heading', { name: 'No relics yet' })).toBeInTheDocument();
  expect(
    screen.getByText(
      /Relics are things Octo makes for you: pages, documents, dashboards, small apps\./,
    ),
  ).toBeInTheDocument();
  expect(screen.queryByRole('listitem')).toBeNull();
});

it('lists a relic whose file is missing with what to do, and nothing that cannot work', async () => {
  lists(
    relic({ missing: true, devices: [device(1)] }),
    relic({ id: 'f'.repeat(16), title: 'Chart', missing: true, source_path: '/srv/tmp/c.html' }),
  );
  show();
  const missing = within(await row('Trip plan'));
  expect(missing.getByText(/Ask Octo to save it again/)).toHaveTextContent('trips/plan.html');
  expect(missing.queryByRole('link')).toBeNull();
  // A path on the server is no use to the reader.
  expect(within(await row('Chart')).queryByText(/srv/)).toBeNull();
  const items = await menu('Chart');
  expect(labels(items)).toEqual(['Devices', 'Remove']);
  await fireEvent.click(items.getByRole('menuitem', { name: 'Devices' }));
  const dialog = within(await screen.findByRole('dialog', { name: 'Devices' }));
  expect(dialog.queryByRole('button', { name: 'Add a device' })).toBeNull();
});

async function openDevices(title: string) {
  await fireEvent.click((await menu(title)).getByRole('menuitem', { name: 'Devices' }));
  return within(await screen.findByRole('dialog', { name: 'Devices' }));
}

it('goes from the devices to adding one', async () => {
  lists(relic({ devices: [device(1)] }));
  api.createRelicDeviceLink.mockReturnValue(new Promise(() => {}));
  show();
  expect(await row('Trip plan')).toHaveTextContent('· 1 device');
  const dialog = await openDevices('Trip plan');
  await fireEvent.click(dialog.getByRole('button', { name: 'Add a device' }));
  await waitFor(() => expect(api.createRelicDeviceLink).toHaveBeenCalledWith('0123456789abcdef'));
  expect(screen.queryByRole('dialog', { name: 'Devices' })).toBeNull();
});

it('asks for one to be removed once a relic has as many devices as it may', async () => {
  lists(relic({ devices: Array.from({ length: 10 }, (_, i) => device(i + 1)) }));
  show();
  const dialog = await openDevices('Trip plan');
  expect(dialog.getByRole('button', { name: 'Add a device' })).toBeDisabled();
  expect(dialog.getByText(/10 devices at most\. Remove one to add another/)).toBeInTheDocument();
});

it('asks before it removes a relic, and says what goes with it', async () => {
  show();
  const dialog = await chooseRemove('Trip plan');
  expect(dialog.getByText(/deleted with everything saved in it, and its devices/)).toBeVisible();
  expect(api.removeRelic).not.toHaveBeenCalled();
  lists();
  await fireEvent.click(dialog.getByRole('button', { name: 'Remove' }));
  await waitFor(() => expect(api.removeRelic).toHaveBeenCalledWith('0123456789abcdef'));
  expect(await screen.findByText('No relics yet')).toBeInTheDocument();
  expect(notices.notifySuccess).toHaveBeenCalledWith('Relic removed.');
});

it('removes the device that was asked about, from its own relic', async () => {
  lists(relic({ devices: [device(8, 'Safari on iPad'), device(7, 'Chrome on Android')] }));
  show();
  const devices = await openDevices('Trip plan');
  await fireEvent.click(devices.getByRole('button', { name: 'Remove Chrome on Android' }));
  const dialog = within(await screen.findByRole('dialog', { name: 'Remove device' }));
  expect(dialog.getByText(/can no longer open Trip plan, from now on/)).toBeVisible();
  lists(relic({ devices: [device(8, 'Safari on iPad')] }));
  await fireEvent.click(dialog.getByRole('button', { name: 'Remove' }));
  await waitFor(() => expect(api.removeRelicDevice).toHaveBeenCalledWith('0123456789abcdef', 7));
  // The list of devices stays open and follows.
  const left = within(await screen.findByRole('dialog', { name: 'Devices' }));
  await waitFor(() => expect(left.queryByText('Chrome on Android')).toBeNull());
  expect(left.getByText('Safari on iPad')).toBeInTheDocument();
});

it('takes one that was removed elsewhere as done, and keeps the dialog for a failure', async () => {
  show();
  const dialog = await chooseRemove('Trip plan');
  api.removeRelic.mockRejectedValueOnce(failure(500)).mockRejectedValueOnce(failure(404));
  await fireEvent.click(dialog.getByRole('button', { name: 'Remove' }));
  expect(await dialog.findByText('refused')).toBeInTheDocument();
  expect(notices.notifySuccess).not.toHaveBeenCalled();
  await fireEvent.click(dialog.getByRole('button', { name: 'Remove' }));
  await waitFor(() => expect(notices.notifySuccess).toHaveBeenCalledWith('Relic removed.'));
});

it('says so where relics are switched off', async () => {
  api.getRelics.mockRejectedValue(failure(404));
  show();
  expect(await screen.findByText('Relics are switched off on this server.')).toBeInTheDocument();
  expect(screen.queryByText('Relics could not be loaded.')).toBeNull();
});

it('offers to try again when the list could not be read', async () => {
  api.getRelics.mockRejectedValueOnce(failure(500));
  show();
  expect(await screen.findByText('Relics could not be loaded.')).toBeInTheDocument();
  await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  expect(await row('Trip plan')).toBeInTheDocument();
});

it('ends the session on a 401', async () => {
  api.getRelics.mockRejectedValue(new api.AuthError());
  const expireSession = vi.fn();
  show(expireSession);
  await waitFor(() => expect(expireSession).toHaveBeenCalled());
});

it('reads the list again when the page comes back into view', async () => {
  show();
  await row('Trip plan');
  lists(relic({ devices: [device(3, 'Safari on iPad')] }));
  document.dispatchEvent(new Event('visibilitychange'));
  await waitFor(async () => expect(await row('Trip plan')).toHaveTextContent('· 1 device'));
});

function share(more: Partial<RelicShare> = {}): RelicShare {
  return {
    follows: false,
    older: false,
    missing: false,
    expires_at: '2027-01-26T10:00:00Z',
    shared_at: '2026-12-27T10:00:00Z',
    by_link: true,
    together: false,
    readers: [],
    ...more,
  };
}

it('says which relics are shared, what of them and until when', async () => {
  lists(
    relic({ share: share() }),
    relic({
      id: '1'.repeat(16),
      title: 'Chart',
      share: share({ follows: true, expires_at: null }),
    }),
    relic({ id: '2'.repeat(16), title: 'Notes' }),
  );
  show();
  const one = within(await row('Trip plan'));
  expect(one.getByText(/Anyone with the link/)).toHaveTextContent(
    /one version, until .*(Jan|2027)/,
  );
  expect(one.queryByText(/older than yours/)).toBeNull();
  const later = within(await row('Chart'));
  expect(later.getByText(/this and later versions/)).toHaveTextContent('until you stop it');
  expect(within(await row('Notes')).queryByText('Shared')).toBeNull();
});

const reader = (
  label: string,
  kind: RelicReader['kind'] = 'user',
  state: RelicReader['state'] = 'ok',
): RelicReader => ({ kind, id: label.toLowerCase(), label, state });

it.each([
  ['Bob gets one version', { by_link: false, readers: [reader('Bob')] }],
  [
    'Bob and Family (group) get this and later versions',
    { by_link: false, follows: true, readers: [reader('Bob'), reader('Family', 'group')] },
  ],
  [
    'Bob, Carol, Erin, 2 more and anyone with the link get one version',
    { readers: ['Bob', 'Carol', 'Erin', 'Frank', 'Liam'].map((name) => reader(name)) },
  ],
  // An entry that lets nobody in is not said to.
  [
    'Bob gets one version',
    { by_link: false, readers: [reader('Bob'), reader('Dave', 'user', 'disabled')] },
  ],
  [
    'Nobody it is shared with can open it now.',
    { by_link: false, readers: [reader('Club', 'group', 'archived')] },
  ],
])('says who gets it: %s', async (said, more: Partial<RelicShare>) => {
  lists(relic({ share: share(more) }));
  show();
  await row('Trip plan');
  const line = screen.getByText(/ version|can open it now/);
  expect(line.textContent?.replace(/\s+/g, ' ').trim()).toMatch(
    new RegExp(`^${said.replace(/[().]/g, '\\$&')}`),
  );
});

it.each([
  [/^Stop sharing Trip plan\? Its link stops working .* makes a new one\.$/, {}],
  [
    /^Stop sharing Trip plan\? The people and groups .* can no longer open it\.$/,
    { by_link: false, readers: [reader('Bob')] },
  ],
  [/can no longer open it, and its link stops working .* for good\./, { readers: [reader('Bob')] }],
])('says what stopping ends: %s', async (said, more: Partial<RelicShare>) => {
  lists(relic({ share: share(more) }));
  show();
  await fireEvent.click((await menu('Trip plan')).getByRole('menuitem', { name: 'Stop sharing' }));
  const dialog = within(await screen.findByRole('dialog', { name: 'Stop sharing' }));
  expect(dialog.getByText(said)).toBeVisible();
});

it('says when the shared version is older, and when its copy is gone', async () => {
  lists(
    relic({ share: share({ older: true }) }),
    relic({ id: '1'.repeat(16), title: 'Chart', share: share({ older: true, missing: true }) }),
    // Nothing to share again until the file is back.
    relic({ id: '2'.repeat(16), title: 'Notes', missing: true, share: share({ older: true }) }),
  );
  show();
  expect(within(await row('Trip plan')).getByText(/older than yours/)).toBeInTheDocument();
  const gone = within(await row('Chart'));
  expect(gone.getByText(/opens for nobody you shared it with/)).toBeInTheDocument();
  expect(gone.queryByText(/older than yours/)).toBeNull();
  const lost = within(await row('Notes'));
  expect(lost.queryByText(/older than yours/)).toBeNull();
  expect(labels(await menu('Notes'))).toEqual([
    'Stop sharing',
    'Devices',
    'Reveal source file',
    'Remove',
  ]);
});

it('asks before it ends a link, from the menu and from the dialog', async () => {
  lists(relic({ share: share() }));
  api.getRelicShare.mockResolvedValue({
    digest: 'd1',
    share: { ...share(), digest: 'd1', address: 'https://istota.example.invalid/r/tok' },
    page_address: null,
    options: { users: [], groups: [] },
    this_computer_only: false,
  });
  show();
  await fireEvent.click((await menu('Trip plan')).getByRole('menuitem', { name: 'Stop sharing' }));
  let dialog = within(await screen.findByRole('dialog', { name: 'Stop sharing' }));
  expect(dialog.getByText(/for everyone who has it, for good/)).toBeVisible();
  await fireEvent.click(dialog.getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

  await fireEvent.click((await menu('Trip plan')).getByRole('menuitem', { name: 'Share' }));
  await fireEvent.click(await screen.findByRole('button', { name: 'Stop sharing' }));
  dialog = within(await screen.findByRole('dialog', { name: 'Stop sharing' }));
  expect(api.unshareRelic).not.toHaveBeenCalled();
  await fireEvent.click(dialog.getByRole('button', { name: 'Stop sharing' }));
  await waitFor(() => expect(api.unshareRelic).toHaveBeenCalledWith('0123456789abcdef'));
  expect(notices.notifySuccess).toHaveBeenCalledWith('No longer shared.');
});

it('lists what others shared below the own ones, with who did and until when, and only Open', async () => {
  shares([relic()], CHORES, { ...CHORES, id: 'b'.repeat(16), title: 'Notes', expires_at: null });
  show();
  const list = within(await screen.findByRole('list', { name: 'Shared with you' }));
  expect(list.getAllByRole('listitem')).toHaveLength(2);
  const own = screen.getByRole('listitem', { name: 'Trip plan' });
  const shared = list.getByRole('listitem', { name: 'Chores' });
  expect(own.compareDocumentPosition(shared)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  expect(shared).toHaveTextContent(/Shared by Erin, until .*(Jan|2027)/);
  expect(list.getByRole('listitem', { name: 'Notes' })).toHaveTextContent('until they stop it');
  const link = within(shared).getByRole('link', { name: 'Chores' });
  expect(link).toHaveAttribute('href', CHORES.address);
  expect(link).toHaveAttribute('data-sveltekit-reload');
  const items = await menu('Chores');
  expect(labels(items)).toEqual(['Open']);
  const open = items.getByRole('menuitem', { name: 'Open' });
  expect(open).toHaveAttribute('href', CHORES.address);
  expect(open).toHaveAttribute('data-sveltekit-reload');
});

it('has no such list while nothing is shared with the user', async () => {
  show();
  await row('Trip plan');
  expect(screen.queryByText('Shared with you')).toBeNull();
  expect(screen.getAllByRole('list')).toHaveLength(1);
});

it('says that none are the user’s own beside those of others', async () => {
  shares([], CHORES);
  show();
  expect(await row('Chores')).toBeInTheDocument();
  expect(screen.getByRole('heading', { name: 'No relics of your own yet' })).toBeInTheDocument();
  expect(screen.getByText(/Relics are things Octo makes for you/)).toBeInTheDocument();
  expect(screen.queryByText(/^Pages Octo made for you/)).toBeNull();
});
