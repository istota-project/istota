import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

vi.mock('$lib/components/location/LocationMap.svelte', () => ({
  default: () => ({ refit: () => {}, flyTo: () => {} }),
}));

import { getDaySummary, getLocationPings, type LocationPing } from '$lib/api';
import { __history } from '../../../../vitest-stubs/app-navigation';
import Page from './+page.svelte';

beforeEach(() => {
  __history.reset('/istota/location/history');
  localStorage.clear();
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date(2026, 0, 1, 0, 30));
  vi.mocked(getLocationPings).mockResolvedValue({ pings: [], count: 0 });
  vi.mocked(getDaySummary).mockResolvedValue({
    date: '2025-12-31',
    timezone: 'UTC',
    ping_count: 0,
    transit_pings: 0,
    stops: [],
    activities: [],
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

it('opens yesterday across a year boundary in the controls and day requests', async () => {
  render(Page);
  await waitFor(() => expect(getDaySummary).toHaveBeenCalledTimes(1));
  expect(getDaySummary).toHaveBeenCalledWith('2025-12-31');
  expect(getLocationPings).toHaveBeenCalledWith({ date: '2025-12-31' });
  expect(screen.getByLabelText('From date')).toHaveValue('2025-12-31');
  expect(screen.getByLabelText('To date')).toHaveValue('2025-12-31');
  expect(screen.getByRole('button', { name: /^Date range(?: |$)/ })).toHaveTextContent('Yesterday');
});

it('keeps an explicit day from a link', async () => {
  __history.reset('/istota/location/history?date=2026-01-01');
  render(Page);
  await waitFor(() => expect(getDaySummary).toHaveBeenCalledWith('2026-01-01'));
  expect(getLocationPings).toHaveBeenCalledWith({ date: '2026-01-01' });
  expect(screen.getByRole('button', { name: /^Date range(?: |$)/ })).toHaveTextContent('Today');
});

it('keeps an explicit range from a link', async () => {
  __history.reset('/istota/location/history?start=2025-12-20&end=2025-12-25');
  render(Page);
  await waitFor(() =>
    expect(getLocationPings).toHaveBeenCalledWith({
      start: '2025-12-20',
      end: '2025-12-25',
      limit: '50000',
    }),
  );
  expect(getDaySummary).not.toHaveBeenCalled();
  expect(screen.getByLabelText('From date')).toHaveValue('2025-12-20');
  expect(screen.getByLabelText('To date')).toHaveValue('2025-12-25');
});

function ping(n: number): LocationPing {
  return {
    timestamp: `2025-12-31T0${n}:00:00Z`,
    lat: 40 + n / 100,
    lon: -74,
    altitude: null,
    accuracy: 10,
    place: null,
    speed: null,
    battery: null,
    activity_type: null,
  };
}

// ISSUE-1215: only the answer for the range on screen may land.
it('a slow answer for the old range does not replace the new range', async () => {
  let releaseSlow: (v: { pings: LocationPing[]; count: number }) => void = () => {};
  vi.mocked(getLocationPings)
    .mockImplementationOnce(() => new Promise((r) => (releaseSlow = r)))
    .mockResolvedValue({ pings: [ping(1)], count: 1 });
  render(Page);
  await waitFor(() => expect(getLocationPings).toHaveBeenCalledTimes(1));
  const from = screen.getByLabelText('From date');
  await fireEvent.input(from, { target: { value: '2025-12-20' } });
  await fireEvent.change(from);
  await waitFor(() => expect(getLocationPings).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(screen.getByText('1 pings')).toBeInTheDocument());

  releaseSlow({ pings: [ping(1), ping(2), ping(3)], count: 3 });
  await new Promise((r) => setTimeout(r, 20));
  expect(screen.getByLabelText('From date')).toHaveValue('2025-12-20');
  expect(screen.queryByText('3 pings')).toBeNull();
  expect(screen.getByText('1 pings')).toBeInTheDocument();
});
