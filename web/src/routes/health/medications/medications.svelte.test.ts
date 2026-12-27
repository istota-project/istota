import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { Medication } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

import Page from './+page.svelte';

function med(overrides: Partial<Medication> & { id: number; name: string }): Medication {
  return {
    generic_name: null,
    dose: null,
    dose_unit: null,
    frequency: null,
    route: null,
    category: 'prescription',
    prescriber: null,
    pharmacy: null,
    reason: null,
    start_date: null,
    end_date: null,
    active: true,
    encounter_id: null,
    notes: null,
    source: 'manual',
    created_at: '2026-01-01 00:00:00',
    document_count: 0,
    ...overrides,
  };
}

const statin = med({
  id: 1,
  name: 'Lipitor',
  generic_name: 'Atorvastatin',
  dose: '20',
  dose_unit: 'mg',
  frequency: 'daily',
  prescriber: 'Dr. Example',
  start_date: '2026-01-15',
});
const vitamin = med({ id: 2, name: 'Vitamin D3', category: 'supplement', dose: '5000' });
const painkiller = med({ id: 3, name: 'Ibuprofen', category: 'otc' });
const oldCourse = med({
  id: 4,
  name: 'Amoxicillin',
  active: false,
  start_date: '2025-03-01',
  end_date: '2025-03-10',
});
const laterCourse = med({
  id: 5,
  name: 'Prednisone',
  active: false,
  start_date: '2025-06-01',
  end_date: '2025-06-08',
});
const unknownStop = med({ id: 6, name: 'Melatonin', category: 'supplement', active: false });

function tableRows(label: string): string[] {
  const table = screen.getByRole('table', { name: label });
  return within(table)
    .getAllByRole('row')
    .slice(1)
    .map((row) => row.querySelector('td.cell-primary a')?.textContent ?? '');
}

async function choose(item: string, name: string) {
  await fireEvent.click(screen.getByRole('button', { name: `Actions for ${name}` }));
  await fireEvent.click(await screen.findByRole('menuitem', { name: item }));
}

beforeEach(() => {
  vi.clearAllMocks();
  api.listMedications.mockResolvedValue({
    medications: [statin, vitamin, painkiller, oldCourse, unknownStop, laterCourse],
  });
});

afterEach(() => cleanup());

describe('medications list', () => {
  it('loads every row once and splits it into the three sections', async () => {
    render(Page);
    await screen.findByRole('table', { name: 'Prescriptions' });
    expect(api.listMedications).toHaveBeenCalledTimes(1);
    expect(api.listMedications).toHaveBeenCalledWith({ status: 'all', limit: 500 });

    expect(tableRows('Prescriptions')).toEqual(['Lipitor']);
    expect(tableRows('OTC and supplements')).toEqual(['Vitamin D3', 'Ibuprofen']);
    // Newest end date first, an unknown end date last.
    expect(tableRows('Stopped')).toEqual(['Prednisone', 'Amoxicillin', 'Melatonin']);

    const prescriptions = screen.getByRole('table', { name: 'Prescriptions' });
    expect(within(prescriptions).getByText('Atorvastatin')).toBeTruthy();
    expect(within(prescriptions).getByRole('cell', { name: 'Dr. Example' })).toBeTruthy();
    const other = screen.getByRole('table', { name: 'OTC and supplements' });
    expect(within(other).queryByRole('columnheader', { name: 'Prescriber' })).toBeNull();
    expect(within(other).getByRole('cell', { name: 'Supplement' })).toBeTruthy();
    expect(within(other).getByRole('cell', { name: 'OTC' })).toBeTruthy();
  });

  it('shows one empty state when nothing is current', async () => {
    api.listMedications.mockResolvedValue({ medications: [] });
    render(Page);
    expect(await screen.findByText('No current medications recorded.')).toBeTruthy();
    expect(screen.queryByRole('table')).toBeNull();
    expect(screen.queryByText('Prescriptions')).toBeNull();
  });

  it('gives an empty section its own empty state', async () => {
    api.listMedications.mockResolvedValue({ medications: [vitamin] });
    render(Page);
    expect(await screen.findByText('No current prescriptions.')).toBeTruthy();
    expect(tableRows('OTC and supplements')).toEqual(['Vitamin D3']);
  });

  it('stops a medication on the date the dialog holds', async () => {
    api.discontinueMedication.mockResolvedValue({ status: 'ok', end_date: '2026-04-02' });
    render(Page);
    await screen.findByRole('table', { name: 'Prescriptions' });
    await choose('Stop', 'Lipitor');

    const dialog = await screen.findByRole('dialog');
    const input = within(dialog).getByLabelText('End date');
    await fireEvent.input(input, { target: { value: '2026-04-02' } });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Stop' }));

    await waitFor(() => expect(api.discontinueMedication).toHaveBeenCalledWith(1, '2026-04-02'));
    await waitFor(() => expect(api.listMedications).toHaveBeenCalledTimes(2));
  });

  it('opens the stop dialog without focusing its date field (ISSUE-1306)', async () => {
    // A rect per element, or jsdom's `tabbable` finds no field to focus.
    const rects = vi
      .spyOn(Element.prototype, 'getClientRects')
      .mockReturnValue([new DOMRect(0, 0, 10, 10)] as unknown as DOMRectList);
    try {
      render(Page);
      await screen.findByRole('table', { name: 'Prescriptions' });
      await choose('Stop', 'Lipitor');
      const dialog = await screen.findByRole('dialog');
      await waitFor(() => expect(dialog).toHaveFocus());
      expect(within(dialog).getByLabelText('End date')).not.toHaveFocus();
    } finally {
      rects.mockRestore();
    }
  });

  it('offers no Stop on a stopped row', async () => {
    render(Page);
    await screen.findByRole('table', { name: 'Stopped' });
    await fireEvent.click(screen.getByRole('button', { name: 'Actions for Amoxicillin' }));
    await screen.findByRole('menuitem', { name: 'Delete' });
    expect(screen.queryByRole('menuitem', { name: 'Stop' })).toBeNull();
  });

  it('shows a failed delete in its dialog and keeps the row', async () => {
    api.deleteMedication.mockRejectedValue(new Error('medication not found'));
    render(Page);
    await screen.findByRole('table', { name: 'Prescriptions' });
    await choose('Delete', 'Lipitor');
    const dialog = await screen.findByRole('dialog');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));

    expect(await within(dialog).findByText('medication not found')).toBeTruthy();
    expect(api.deleteMedication).toHaveBeenCalledWith(1);
    expect(tableRows('Prescriptions')).toEqual(['Lipitor']);
    expect(api.listMedications).toHaveBeenCalledTimes(1);
  });

  it('saves a new medication from the add form and reloads', async () => {
    api.createMedication.mockResolvedValue({ status: 'ok', id: 9 });
    api.listMedications.mockResolvedValue({ medications: [] });
    render(Page);
    await screen.findByText('No current medications recorded.');
    await fireEvent.click(screen.getAllByRole('button', { name: 'Add medication' })[0]);
    await fireEvent.input(screen.getByLabelText('Name'), { target: { value: 'Fish oil' } });
    await fireEvent.input(screen.getByLabelText('Start date'), {
      target: { value: '2026-02-01' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(api.createMedication).toHaveBeenCalledTimes(1));
    expect(api.createMedication.mock.calls[0][0]).toMatchObject({
      name: 'Fish oil',
      category: 'prescription',
      start_date: '2026-02-01',
    });
  });

  it('edits a row in the same dialog, sending only what changed', async () => {
    api.updateMedication.mockResolvedValue({ status: 'ok' });
    render(Page);
    await screen.findByRole('table', { name: 'Prescriptions' });
    await choose('Edit', 'Lipitor');
    const dialog = await screen.findByRole('dialog');
    await fireEvent.input(within(dialog).getByLabelText('Dose'), { target: { value: '40' } });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(api.updateMedication).toHaveBeenCalledWith(1, { dose: '40' }));
    await waitFor(() => expect(api.listMedications).toHaveBeenCalledTimes(2));
  });
});
