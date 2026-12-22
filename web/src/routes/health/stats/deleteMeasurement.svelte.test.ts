import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { __history } from '../../../../vitest-stubs/app-navigation';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

/** Deleting a measurement entered by mistake (ISSUE-1400). */

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
vi.mock('chart.js', () => ({
  Chart: class {
    static register() {}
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

import {
  deleteHealthStat,
  getHealthSettings,
  healthStatsSeries,
  listHealthStats,
  type HealthStat,
} from '$lib/api';
import Page from './+page.svelte';

let stored: HealthStat[];

function stat(id: number, value: number, over: Partial<HealthStat> = {}): HealthStat {
  return {
    id,
    metric: 'weight',
    measured_at: `2026-12-${String(id).padStart(2, '0')}T09:00:00Z`,
    value,
    unit: 'kg',
    source: 'manual',
    notes: null,
    ...over,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  __history.reset('/istota/health/stats/?range=all');
  stored = [stat(1, 82), stat(2, 825)];
  vi.mocked(getHealthSettings).mockResolvedValue({
    settings: {
      dob: null,
      height_cm: null,
      sex: null,
      display_units: { weight: 'kg', height: 'cm', temp: 'C' },
    },
  });
  vi.mocked(listHealthStats).mockImplementation((async (
    p: { metric?: string; limit?: number; offset?: number } = {},
  ) => {
    const newest = stored.filter((s) => !p.metric || s.metric === p.metric).reverse();
    const from = p.offset ?? 0;
    return { stats: newest.slice(from, from + (p.limit ?? 200)) };
  }) as never);
  vi.mocked(healthStatsSeries).mockResolvedValue({ metric: 'weight', points: [] });
  vi.mocked(deleteHealthStat).mockImplementation(async (id) => {
    stored = stored.filter((s) => s.id !== id);
    return { status: 'ok' };
  });
});
afterEach(cleanup);

const table = () => screen.findByRole('table', { name: 'Measurements' });

async function askDelete(name: string) {
  await table();
  await fireEvent.click(screen.getByRole('button', { name: `Actions for ${name}` }));
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Delete' }));
  return await screen.findByRole('dialog');
}

describe('deleting a measurement', () => {
  it('asks first, then removes the row and refreshes the headline value', async () => {
    const { container } = render(Page);
    const dialog = await askDelete('Weight 825 kg');
    expect(deleteHealthStat).not.toHaveBeenCalled();
    expect(dialog).toHaveTextContent('Weight 825 kg');
    expect(dialog).not.toHaveTextContent('adds it');

    await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));

    await waitFor(() => expect(deleteHealthStat).toHaveBeenCalledWith(2));
    await waitFor(() =>
      expect(container.querySelector('.metric-tile .value')).toHaveTextContent('82kg'),
    );
    expect(await table()).not.toHaveTextContent('825 kg');
    expect(await table()).toHaveTextContent('82 kg');
  });

  it.each([
    ['garmin', 'A Garmin sync that covers its day adds it again'],
    ['lab_panel', 'Saving that report again adds it back'],
  ])('says when a measurement from %s can come back', async (source, says) => {
    stored = [stat(1, 82, { source })];
    render(Page);
    expect(await askDelete('Weight 82 kg')).toHaveTextContent(says);
  });

  it('keeps the dialog and the row when the delete fails', async () => {
    vi.mocked(deleteHealthStat).mockRejectedValue(new Error('no answer'));
    render(Page);
    const dialog = await askDelete('Weight 825 kg');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(dialog).toHaveTextContent('no answer'));
    expect(await table()).toHaveTextContent('825 kg');
  });

  it('shows a measurement stored with a day alone without a time', async () => {
    stored = [stat(1, 82, { measured_at: '2026-05-08' })];
    render(Page);
    const row = within(await table()).getAllByRole('row')[1];
    expect(row.querySelector('time')).toHaveTextContent(/8/);
    expect(row.querySelector('time')!.textContent).not.toContain(':');
  });

  it('starts over when a sync put a whole page above the rows it holds', async () => {
    const many = (from: number, n: number) =>
      Array.from({ length: n }, (_, i) => stat(from + i, from + i));
    stored = many(1, 60);
    render(Page);
    await table();
    stored = [...stored, ...many(61, 50)];
    await fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
    await waitFor(async () => expect(await table()).toHaveTextContent('110 kg'));
  });

  it('reads the next page from after the rows it still holds', async () => {
    stored = Array.from({ length: 60 }, (_, i) =>
      stat(i + 1, i + 1, { measured_at: '2026-12-01T09:00:00Z' }),
    );
    render(Page);
    const dialog = await askDelete('Weight 60 kg');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    await fireEvent.click(screen.getByRole('button', { name: 'Load more' }));

    await waitFor(async () =>
      expect(within(await table()).getAllByRole('row')).toHaveLength(1 + 59),
    );
  });
});
