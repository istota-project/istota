import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

import Page from './+page.svelte';

beforeEach(() => {
  vi.clearAllMocks();
  api.uploadHealthPanel.mockResolvedValue({ status: 'ok', id: 7 });
  api.updateHealthPanel.mockResolvedValue({ status: 'ok' });
  api.saveHealthBiomarkers.mockResolvedValue({ status: 'ok' });
});
afterEach(cleanup);

async function readReport() {
  const { container } = render(Page);
  await fireEvent.change(container.querySelector('input[type="file"]')!, {
    target: { files: [new File(['x'], 'report.png', { type: 'image/png' })] },
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Read file' }));
  return screen.findByRole('table', { name: 'Markers' });
}

it('reviews what was read, then saves the panel and its markers', async () => {
  api.extractHealthPanel.mockResolvedValue({
    biomarkers: [{ name: 'WBC', value: 7.4, unit: 'K/uL', flag: null }],
    warnings: [],
    drawn_at: '2025-11-28',
    lab_name: 'Example Lab',
  });
  await readReport();
  expect(screen.getByLabelText('Lab')).toHaveValue('Example Lab');
  await fireEvent.click(screen.getByRole('button', { name: 'Confirm and save' }));
  await waitFor(() => expect(api.saveHealthBiomarkers).toHaveBeenCalled());
  expect(api.updateHealthPanel).toHaveBeenCalledWith(
    7,
    expect.objectContaining({ drawn_at: '2025-11-28', lab_name: 'Example Lab' }),
  );
  const [id, markers, confirmed] = api.saveHealthBiomarkers.mock.calls[0];
  expect([id, confirmed]).toEqual([7, true]);
  expect(markers).toEqual([expect.objectContaining({ name: 'WBC', value: 7.4 })]);
});

it('still opens the review when the report could not be read', async () => {
  api.extractHealthPanel.mockRejectedValue(new Error('No text in the file'));
  await readReport();
  expect(screen.getByRole('alert')).toHaveTextContent('No text in the file');
  expect(screen.getByRole('button', { name: 'Add marker' })).toBeTruthy();
});
