import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { page } from '../../../../../vitest-stubs/app-state.svelte';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

import Page from './+page.svelte';

const marker = (id: number, name: string, value: number, high: number, flag: string | null) => ({
  id,
  panel_id: 5,
  name,
  display_name: null,
  value,
  unit: 'mg/dL',
  ref_range_low: null,
  ref_range_high: high,
  flag,
});

beforeEach(() => {
  vi.clearAllMocks();
  page.url = new URL('http://localhost/istota/health/labs/panel?id=5');
  api.getHealthPanel.mockImplementation(async () => ({
    panel: {
      id: 5,
      drawn_at: '2026-01-10',
      lab_name: 'Example Lab',
      panel_type: 'Lipid',
      specimen: null,
      encounter_id: null,
      draft: true,
    },
    biomarkers: [marker(1, 'Cholesterol_Total', 193, 200, null), marker(2, 'LDL', 107, 100, 'H')],
    source: { available: false, mime: null },
  }));
  api.listEncounters.mockResolvedValue({ encounters: [] });
  api.saveHealthBiomarkers.mockResolvedValue({ status: 'ok' });
});
afterEach(() => {
  cleanup();
  page.url = new URL('http://localhost/');
});

it('lists each marker with its range, and counts the flagged ones', async () => {
  render(Page);
  const table = await screen.findByRole('table', { name: 'Markers' });
  const [, total, ldl] = within(table).getAllByRole('row');
  expect(within(total).getByRole('link', { name: 'Cholesterol Total' })).toBeTruthy();
  expect(within(total).getByRole('cell', { name: '≤ 200' })).toBeTruthy();
  expect(within(ldl).getAllByText('H').length).toBeGreaterThan(0);
  expect(screen.getByText("1 outside the lab's range")).toBeTruthy();
  expect(screen.getByText('Draft')).toBeTruthy();
});

it('edits, adds and removes markers in place, and saves the rows left', async () => {
  render(Page);
  await fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
  await fireEvent.input(screen.getByLabelText('Value of Cholesterol Total'), {
    target: { value: '180' },
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Remove LDL' }));
  await fireEvent.click(screen.getByRole('button', { name: 'Add marker' }));
  await fireEvent.input(screen.getAllByLabelText('Marker name')[1], { target: { value: 'HDL' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Save and confirm' }));

  await waitFor(() => expect(api.saveHealthBiomarkers).toHaveBeenCalledTimes(1));
  const [id, rows, confirmed] = api.saveHealthBiomarkers.mock.calls[0];
  expect([id, confirmed]).toEqual([5, true]);
  expect(rows).toMatchObject([
    { name: 'Cholesterol_Total', value: 180 },
    { name: 'HDL', value: 0 },
  ]);
});

it('drops what was typed on Cancel', async () => {
  render(Page);
  await fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
  await fireEvent.input(screen.getByLabelText('Value of LDL'), { target: { value: '1' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(api.getHealthPanel).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(screen.getAllByText('107').length).toBeGreaterThan(0));
  expect(api.saveHealthBiomarkers).not.toHaveBeenCalled();
});
