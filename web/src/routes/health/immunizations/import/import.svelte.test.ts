import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

import Page from './+page.svelte';

const row = (name: string, date: string | null, confidence: string) => ({
  name,
  product_name: null,
  date_given: date,
  dose_number: null,
  lot_number: null,
  notes: null,
  confidence,
});

beforeEach(() => {
  vi.clearAllMocks();
  api.listImmunizationRefs.mockResolvedValue({ refs: [] });
  api.bulkInsertImmunizations.mockResolvedValue({ status: 'ok', ids: [1] });
});
afterEach(cleanup);

async function readCard(rows: ReturnType<typeof row>[]) {
  api.extractImmunizations.mockResolvedValue({ document_id: 9, warnings: [], rows });
  const { container } = render(Page);
  await fireEvent.change(container.querySelector('input[type="file"]')!, {
    target: { files: [new File(['x'], 'card.png', { type: 'image/png' })] },
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Read file' }));
  return screen.findByRole('table');
}

it('reads a file, then saves the rows left after the review', async () => {
  const table = await readCard([
    row('Influenza', '2025-11-12', 'high'),
    row('COVID-19', '2024-10-04', 'low'),
  ]);
  expect(within(table).queryByText('Clear')).toBeNull();
  expect(within(table).getByText('Unsure')).toBeTruthy();

  await fireEvent.click(within(table).getAllByRole('button', { name: /^Remove/ })[1]);
  await fireEvent.click(screen.getByRole('button', { name: /^Import 1/ }));
  expect(api.bulkInsertImmunizations).toHaveBeenCalledWith(
    [row('Influenza', '2025-11-12', 'high')],
    9,
  );
});

it('sends nothing while a row has no date', async () => {
  await readCard([row('Influenza', null, 'medium')]);
  await fireEvent.click(screen.getByRole('button', { name: /^Import 1/ }));
  expect(screen.getByRole('alert')).toHaveTextContent('One row needs a date.');
  expect(api.bulkInsertImmunizations).not.toHaveBeenCalled();
});

it('goes back to the first step with the file still picked', async () => {
  await readCard([row('Influenza', '2025-11-12', 'high')]);
  await fireEvent.click(screen.getByRole('button', { name: 'Back' }));
  expect(screen.queryByRole('table')).toBeNull();
  expect(screen.getByText('card.png')).toBeTruthy();
});
