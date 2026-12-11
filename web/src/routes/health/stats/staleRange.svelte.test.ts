import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { __history } from '../../../../vitest-stubs/app-navigation';
import { page } from '../../../../vitest-stubs/app-state.svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

const charts = vi.hoisted(() => [] as { data: { datasets: { data: number[] }[] } }[]);
vi.mock('chart.js', () => ({
  Chart: class {
    static register() {}
    constructor(_canvas: unknown, config: (typeof charts)[number]) {
      charts.push(config);
    }
    destroy() {}
  },
  LineController: class {},
  LineElement: class {},
  PointElement: class {},
  CategoryScale: class {},
  LinearScale: class {},
  Tooltip: class {},
  Filler: class {},
}));

import { getHealthSettings, healthStatsSeries, listHealthStats } from '$lib/api';
import Page from './+page.svelte';

const points = (n: number) =>
  Array.from({ length: n }, (_, i) => ({
    measured_at: `2026-08-${String(i + 1).padStart(2, '0')}T09:00:00Z`,
    value: 70,
    unit: 'kg',
  }));

beforeEach(() => {
  vi.clearAllMocks();
  charts.length = 0;
  __history.reset('/istota/health/stats/');
  vi.mocked(getHealthSettings).mockResolvedValue({
    settings: {
      dob: null,
      height_cm: null,
      sex: null,
      display_units: { weight: 'kg', height: 'cm', temp: 'C' },
    },
  });
  vi.mocked(listHealthStats).mockResolvedValue({
    stats: [
      {
        id: 1,
        metric: 'weight',
        measured_at: '2026-08-20T09:00:00Z',
        value: 70,
        unit: 'kg',
        source: 'manual',
        notes: null,
      },
    ],
  });
});
afterEach(cleanup);

// ISSUE-1215: only the series for the range on screen may reach the charts.
// The range control is held back while a load runs, so the overlap comes from
// a navigation to another `?range=` (a link, or Back to another entry).
it('a slow all-time series does not replace the shorter range chosen after it', async () => {
  let releaseAll: (v: unknown) => void = () => {};
  vi.mocked(healthStatsSeries).mockImplementation(((_metric: string, opts: { since?: string }) =>
    opts.since
      ? Promise.resolve({ metric: 'weight', points: points(1) })
      : new Promise((r) => (releaseAll = r))) as never);
  render(Page);
  await waitFor(() => expect(charts.length).toBeGreaterThan(0));

  await fireEvent.click(await screen.findByRole('radio', { name: 'all' }));
  await waitFor(() => expect(healthStatsSeries).toHaveBeenLastCalledWith('weight', {}));
  page.state = {};
  page.url = new URL('/istota/health/stats/?range=30d', location.origin);
  window.history.replaceState(null, '', page.url);
  await waitFor(() => expect(healthStatsSeries).toHaveBeenCalledTimes(3));
  await waitFor(() =>
    expect(screen.getByRole('radio', { name: '30d' }).getAttribute('aria-checked')).toBe('true'),
  );
  const before = charts.length;

  releaseAll({ metric: 'weight', points: points(5) });
  await new Promise((r) => setTimeout(r, 20));
  expect(charts.slice(before).every((c) => c.data.datasets[0].data.length === 1)).toBe(true);
  expect(charts.at(-1)?.data.datasets[0].data).toHaveLength(1);
});
