import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { ServiceCard } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);

function service(name: string, label: string): ServiceCard {
  return {
    service: name,
    label,
    status: 'configured',
    fields: [],
    configured_keys: [],
    last_updated: null,
  };
}

await fillApiDouble(api, {
  getModuleServices: vi.fn(async () => ({
    module: 'location',
    module_enabled: true,
    services: [service('overland', 'Overland'), service('carto', 'Carto')],
  })),
  getLocationSettingsInfo: vi.fn(async () => ({
    webhook_url: 'https://server.example.com/webhooks/location',
    module_enabled: true,
    place_detection: { accuracy_threshold_m: 100, visit_exit_minutes: 10 },
  })),
  getLocationHistorySummary: vi.fn(async () => ({
    points: 1200,
    first: '2026-01-02T08:00:00Z',
    last: '2026-03-04T08:00:00Z',
    visits: 1,
    timezone: 'Europe/Warsaw',
  })),
  previewLocationHistoryDelete: vi.fn(async () => ({
    since: '2026-03-04T07:30:00+00:00',
    until: null,
    as_of: '2026-03-04T08:30:00+00:00',
    timezone: 'Europe/Warsaw',
    points: 12,
    visits: 1,
  })),
  deleteLocationHistory: vi.fn(async () => ({ points: 12, visits: 1 })),
});

const notices = vi.hoisted(() => ({ notifyError: vi.fn(), notifySuccess: vi.fn() }));
vi.mock('@minot/ui/stores/notices', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  ...notices,
}));

import Page from './+page.svelte';

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

it('puts the This device card above the module service cards', async () => {
  render(Page);
  const overland = await screen.findByRole('heading', { name: 'Overland' });
  const device = screen.getByRole('heading', { name: 'This device' });
  const carto = screen.getByRole('heading', { name: 'Carto' });
  expect(device.compareDocumentPosition(overland) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(device.compareDocumentPosition(carto) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

it('puts Location history first', async () => {
  render(Page);
  const history = await screen.findByRole('heading', { name: 'Location history' });
  const device = await screen.findByRole('heading', { name: 'This device' });
  expect(history.compareDocumentPosition(device) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

async function askToDelete() {
  await fireEvent.click(await screen.findByRole('button', { name: 'Delete 12 points' }));
  return screen.findByRole('dialog', { name: 'Delete location history' });
}

async function choose(label: string) {
  const trigger = await screen.findByLabelText(/Time range to delete/);
  await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(trigger);
  const option = await screen.findByRole('option', { name: label });
  await fireEvent.pointerDown(option, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(option, { pointerType: 'mouse', button: 0 });
}

it('says what is stored, and shows it with the module off', async () => {
  api.getModuleServices.mockResolvedValueOnce({
    module: 'location',
    module_enabled: false,
    services: [],
  });
  render(Page);
  expect((await screen.findByText('1,200')).previousElementSibling?.textContent).toBe('Points');
  expect(screen.queryByRole('heading', { name: 'This device' })).toBeNull();
  expect(await screen.findByRole('button', { name: 'Delete 12 points' })).toBeTruthy();
});

it('names the exact range, then deletes the one it named', async () => {
  render(Page);
  const dialog = await askToDelete();
  const text = dialog.textContent?.replace(/\s+/g, ' ');
  // 07:30Z is 08:30 in the account's zone, whatever zone the browser is in.
  expect(text).toMatch(/Mar 4, 2026, 8:30 AM until now \(Europe\/Warsaw time\)/);
  expect(text).toContain('12 points');
  expect(text).toContain('Your saved places stay. This cannot be undone.');
  expect(api.deleteLocationHistory).not.toHaveBeenCalled();

  await fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
  await waitFor(() =>
    expect(notices.notifySuccess).toHaveBeenCalledWith('Deleted 12 points and 1 visit.'),
  );
  expect(api.deleteLocationHistory).toHaveBeenCalledWith(
    { range: 'hour' },
    expect.objectContaining({ as_of: '2026-03-04T08:30:00+00:00', timezone: 'Europe/Warsaw' }),
  );
  expect(api.getLocationHistorySummary).toHaveBeenCalledTimes(2);
  await waitFor(() =>
    expect(document.activeElement?.textContent).toMatch(/Points.*Visits.*Last point/s),
  );
});

it('takes a custom range only once both days are in order', async () => {
  render(Page);
  await choose('Custom dates');
  const button = screen.getByRole<HTMLButtonElement>('button', { name: 'Delete history' });
  expect(button.disabled).toBe(true);
  expect(screen.getByRole('status').textContent).toBe('Choose the first and the last day.');
  await fireEvent.input(screen.getByLabelText('First day'), { target: { value: '2026-03-04' } });
  await fireEvent.input(screen.getByLabelText('Last day'), { target: { value: '2026-03-02' } });
  expect(button.disabled).toBe(true);
  expect(screen.getByText('The first day is after the last one.')).toBeTruthy();
  await fireEvent.input(screen.getByLabelText('First day'), { target: { value: '2026-03-01' } });
  const dialog = await askToDelete();
  expect(api.previewLocationHistoryDelete).toHaveBeenCalledWith({
    range: 'days',
    from: '2026-03-01',
    to: '2026-03-02',
  });
  expect(dialog.textContent).toMatch(/from Mar 1, 2026 to Mar 2, 2026, both days included/);
});

it('reports a delete that failed', async () => {
  api.deleteLocationHistory.mockRejectedValueOnce(new Error('Your time zone changed.'));
  render(Page);
  await askToDelete();
  await fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
  await waitFor(() => expect(notices.notifyError).toHaveBeenCalledWith('Your time zone changed.'));
  expect(notices.notifySuccess).not.toHaveBeenCalled();
});

it('counts the range first, and offers no delete where nothing is stored', async () => {
  const preview = await api.previewLocationHistoryDelete();
  api.previewLocationHistoryDelete.mockResolvedValue({ ...preview, points: 0, visits: 0 });
  try {
    render(Page);
    await screen.findByText(/Nothing is stored in this time/);
    const button = screen.getByRole<HTMLButtonElement>('button', { name: 'Delete history' });
    expect(button.disabled).toBe(true);
  } finally {
    api.previewLocationHistoryDelete.mockResolvedValue(preview);
  }
});

it('shows only the empty state when nothing is stored', async () => {
  api.getLocationHistorySummary.mockResolvedValueOnce({
    points: 0,
    first: null as never,
    last: null as never,
    visits: 0,
    timezone: 'UTC',
  });
  render(Page);
  await screen.findByText('No location history is stored.');
  expect(screen.queryByRole('button', { name: /^Delete/ })).toBeNull();
});
