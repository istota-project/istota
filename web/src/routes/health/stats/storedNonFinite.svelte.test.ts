import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, waitFor } from '@testing-library/svelte';
import { __history } from '../../../../vitest-stubs/app-navigation';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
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
import { getHealthSettings, listHealthStats, healthStatsSeries } from '$lib/api';
import Page from './+page.svelte';

beforeEach(() => {
  vi.clearAllMocks();
  __history.reset('/istota/health/stats/');
  vi.mocked(getHealthSettings).mockResolvedValue({
    settings: {
      dob: null,
      height_cm: 180,
      sex: null,
      display_units: { weight: 'kg', height: 'cm', temp: 'C' },
    },
  });
  // The server sends null for an infinity stored before it refused them (ISSUE-1182).
  vi.mocked(listHealthStats).mockResolvedValue({
    stats: [
      {
        id: 1,
        metric: 'weight',
        measured_at: '2026-08-20T09:00:00Z',
        value: null,
        unit: 'kg',
        source: 'manual',
        notes: null,
      },
    ],
  });
  vi.mocked(healthStatsSeries).mockResolvedValue({ metric: 'weight', points: [] });
});
afterEach(cleanup);

describe('a stored non-finite reading', () => {
  it('shows as no value, not as zero, and gives no BMI', async () => {
    const { container } = render(Page);
    await waitFor(() => expect(container.querySelector('.metric-tile .value')).not.toBeNull());
    const tile = container.querySelector('.metric-tile')!;
    expect(tile.querySelector('.value')!.textContent!.trim()).toBe('—');
    expect(tile.textContent).not.toContain('BMI');
  });
});
