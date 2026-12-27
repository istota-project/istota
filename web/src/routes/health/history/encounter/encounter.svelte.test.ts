import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { page } from '../../../../../vitest-stubs/app-state.svelte';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

import Page from './+page.svelte';

const encounter = {
  id: 3,
  encounter_date: '2026-01-15',
  encounter_type: 'visit',
  provider: 'Dr. Example',
  facility: 'Example Clinic',
  specialty: 'primary_care',
  reason: 'Annual physical',
  notes: null,
};

beforeEach(() => {
  vi.clearAllMocks();
  page.url = new URL('http://localhost/istota/health/history/encounter?id=3');
  api.getEncounter.mockResolvedValue({
    encounter,
    diagnoses: [],
    panels: [],
    medications: [],
    documents: [],
  });
  api.listDiagnoses.mockResolvedValue({ diagnoses: [] });
  api.updateEncounter.mockResolvedValue({ status: 'ok' });
});
afterEach(() => {
  cleanup();
  page.url = new URL('http://localhost/');
});

it('shows the visit as facts and edits it in a dialog, sending what changed', async () => {
  render(Page);
  expect(await screen.findByRole('heading', { name: 'Annual physical' })).toBeTruthy();
  expect(screen.getByText('Primary care')).toBeTruthy();
  expect(screen.queryByLabelText('Provider')).toBeNull();

  await fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
  const dialog = await screen.findByRole('dialog');
  await fireEvent.input(within(dialog).getByLabelText('Facility'), { target: { value: '' } });
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
  await waitFor(() => expect(api.updateEncounter).toHaveBeenCalledWith(3, { facility: null }));
  await waitFor(() => expect(api.getEncounter).toHaveBeenCalledTimes(2));
});

it('keeps what was typed when the save is refused', async () => {
  api.updateEncounter.mockRejectedValue(new Error('invalid date'));
  render(Page);
  await fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
  const dialog = await screen.findByRole('dialog');
  const reason = within(dialog).getByLabelText('Reason') as HTMLInputElement;
  await fireEvent.input(reason, { target: { value: 'Follow-up' } });
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
  expect(await within(dialog).findByText('invalid date')).toBeTruthy();
  expect(reason.value).toBe('Follow-up');
});
