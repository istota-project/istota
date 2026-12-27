/**
 * The Relics page: what a row offers in each of its states, removing a relic
 * and a device, and what the page does when there is nothing to show.
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { Relic, RelicDevice, RelicShare } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
const goto = vi.hoisted(() => vi.fn());
vi.mock('$app/navigation', async (original) => ({
  ...(await original<typeof import('$app/navigation')>()),
  goto,
}));
const notices = vi.hoisted(() => ({ notifyError: vi.fn(), notifySuccess: vi.fn() }));
vi.mock('@minot/ui/stores/notices', async (original) => ({
  ...(await original<typeof import('@minot/ui/stores/notices')>()),
  ...notices,
}));

import Relics from './relicsHarness.test.svelte';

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
  api.getRelics.mockResolvedValue({ relics, max_devices: 10 });
}

function failure(status: number) {
  return Object.assign(new Error('refused'), { status });
}

const article = (name: string) => screen.findByRole('article', { name });

async function chooseRemove(title: string) {
  await fireEvent.click(await screen.findByRole('button', { name: `Actions for ${title}` }));
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Remove' }));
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
  render(Relics);
  const link = await screen.findByRole('link', { name: 'Trip plan' });
  expect(link).toHaveAttribute('href', '/istota/relics/0123456789abcdef/');
  // The app's router has no page there.
  expect(link).toHaveAttribute('data-sveltekit-reload');
  expect(within(await article('Trip plan')).queryByText('Devices')).toBeNull();
});

it('says what relics are and how to get one while there are none', async () => {
  lists();
  render(Relics);
  expect(await screen.findByRole('heading', { name: 'No relics yet' })).toBeInTheDocument();
  expect(
    screen.getByText(
      /Relics are things Octo makes for you: pages, documents, dashboards, small apps\./,
    ),
  ).toBeInTheDocument();
  expect(screen.queryByRole('article')).toBeNull();
});

it('lists a relic whose file is missing with what to do, and nothing that cannot work', async () => {
  lists(
    relic({ missing: true, devices: [device(1)] }),
    relic({ id: 'f'.repeat(16), title: 'Chart', missing: true, source_path: '/srv/tmp/c.html' }),
  );
  render(Relics);
  const row = within(await article('Trip plan'));
  expect(row.getByText(/Ask Octo to save it again/)).toHaveTextContent('trips/plan.html');
  expect(row.queryByRole('link')).toBeNull();
  expect(row.queryByRole('button', { name: /Add a device/ })).toBeNull();
  expect(row.getByRole('button', { name: /Remove Safari on iPhone/ })).toBeInTheDocument();
  // A path on the server is no use to the reader.
  expect(within(await article('Chart')).queryByText(/srv/)).toBeNull();
});

it('asks for one to be removed once a relic has as many devices as it may', async () => {
  lists(relic({ devices: Array.from({ length: 10 }, (_, i) => device(i + 1)) }));
  render(Relics);
  expect(await screen.findByRole('button', { name: 'Add a device to Trip plan' })).toBeDisabled();
  expect(screen.getByText(/10 devices at most\. Remove one to add another/)).toBeInTheDocument();
});

it('asks before it removes a relic, and says what goes with it', async () => {
  render(Relics);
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
  render(Relics);
  await fireEvent.click(
    await screen.findByRole('button', { name: 'Remove Chrome on Android from Trip plan' }),
  );
  const dialog = within(await screen.findByRole('dialog'));
  expect(dialog.getByText(/can no longer open Trip plan, from now on/)).toBeVisible();
  await fireEvent.click(dialog.getByRole('button', { name: 'Remove' }));
  await waitFor(() => expect(api.removeRelicDevice).toHaveBeenCalledWith('0123456789abcdef', 7));
  await waitFor(() => expect(api.getRelics).toHaveBeenCalledTimes(2));
});

it('takes one that was removed elsewhere as done, and keeps the dialog for a failure', async () => {
  render(Relics);
  const dialog = await chooseRemove('Trip plan');
  api.removeRelic.mockRejectedValueOnce(failure(500)).mockRejectedValueOnce(failure(404));
  await fireEvent.click(dialog.getByRole('button', { name: 'Remove' }));
  expect(await dialog.findByText('refused')).toBeInTheDocument();
  expect(notices.notifySuccess).not.toHaveBeenCalled();
  await fireEvent.click(dialog.getByRole('button', { name: 'Remove' }));
  await waitFor(() => expect(notices.notifySuccess).toHaveBeenCalledWith('Relic removed.'));
});

it('leaves for the dashboard where relics are switched off', async () => {
  api.getRelics.mockRejectedValue(failure(404));
  render(Relics);
  await waitFor(() => expect(goto).toHaveBeenCalledWith('/', { replaceState: true }));
  expect(screen.queryByText('Relics could not be loaded.')).toBeNull();
});

it('offers to try again when the list could not be read', async () => {
  api.getRelics.mockRejectedValueOnce(failure(500));
  render(Relics);
  expect(await screen.findByText('Relics could not be loaded.')).toBeInTheDocument();
  await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  expect(await article('Trip plan')).toBeInTheDocument();
});

it('ends the session on a 401', async () => {
  api.getRelics.mockRejectedValue(new api.AuthError());
  const expireSession = vi.fn();
  render(Relics, { props: { expireSession } });
  await waitFor(() => expect(expireSession).toHaveBeenCalled());
});

it('reads the list again when the page comes back into view', async () => {
  render(Relics);
  await article('Trip plan');
  lists(relic({ devices: [device(3, 'Safari on iPad')] }));
  document.dispatchEvent(new Event('visibilitychange'));
  expect(await screen.findByText('Safari on iPad')).toBeInTheDocument();
});

function share(more: Partial<RelicShare> = {}): RelicShare {
  return {
    follows: false,
    older: false,
    missing: false,
    expires_at: '2027-01-26T10:00:00Z',
    shared_at: '2026-12-27T10:00:00Z',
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
  render(Relics);
  const one = within(await article('Trip plan'));
  expect(one.getByText(/One version/)).toHaveTextContent(/^One version · until .*(Jan|2027)/);
  expect(one.queryByText(/older than yours/)).toBeNull();
  const later = within(await article('Chart'));
  expect(later.getByText(/This and later versions/)).toHaveTextContent('until you stop it');
  expect(within(await article('Notes')).queryByText('Shared')).toBeNull();
});

it('says when the shared version is older, and when its copy is gone', async () => {
  lists(
    relic({ share: share({ older: true }) }),
    relic({ id: '1'.repeat(16), title: 'Chart', share: share({ older: true, missing: true }) }),
    // Nothing to share again until the file is back.
    relic({ id: '2'.repeat(16), title: 'Notes', missing: true, share: share({ older: true }) }),
  );
  render(Relics);
  expect(within(await article('Trip plan')).getByText(/older than yours/)).toBeInTheDocument();
  const gone = within(await article('Chart'));
  expect(gone.getByText(/the link opens nothing/)).toBeInTheDocument();
  expect(gone.queryByText(/older than yours/)).toBeNull();
  const lost = within(await article('Notes'));
  expect(lost.queryByText(/older than yours/)).toBeNull();
  expect(lost.queryByRole('button', { name: 'Share Notes' })).toBeNull();
  expect(lost.getByRole('button', { name: 'Stop sharing Notes' })).toBeInTheDocument();
});

it('asks before it ends a link, from the row and from the dialog', async () => {
  lists(relic({ share: share() }));
  api.getRelicShare.mockResolvedValue({
    digest: 'd1',
    share: { ...share(), address: 'https://istota.example.invalid/r/tok' },
    this_computer_only: false,
  });
  render(Relics);
  await fireEvent.click(await screen.findByRole('button', { name: 'Stop sharing Trip plan' }));
  let dialog = within(await screen.findByRole('dialog', { name: 'Stop sharing' }));
  expect(dialog.getByText(/for everyone who has it, for good/)).toBeVisible();
  await fireEvent.click(dialog.getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

  await fireEvent.click(screen.getByRole('button', { name: 'Share Trip plan' }));
  await fireEvent.click(await screen.findByRole('button', { name: 'Stop sharing' }));
  dialog = within(await screen.findByRole('dialog', { name: 'Stop sharing' }));
  expect(api.unshareRelic).not.toHaveBeenCalled();
  await fireEvent.click(dialog.getByRole('button', { name: 'Stop sharing' }));
  await waitFor(() => expect(api.unshareRelic).toHaveBeenCalledWith('0123456789abcdef'));
  expect(notices.notifySuccess).toHaveBeenCalledWith('No longer shared.');
});
