import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import ImportPreview from './ImportPreview.svelte';
import { preview, previewRow } from './importFixtures';

// The component reads nothing from the API; the mocks keep it that way.
vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
}));
vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifySuccess: vi.fn(),
}));

afterEach(() => cleanup());

function bodyRows(): HTMLElement[] {
  return within(screen.getByRole('table')).getAllByRole('row').slice(1);
}

async function show(label: RegExp) {
  const option = screen.getByRole('radio', { name: label });
  await fireEvent.click(option);
}

describe('ImportPreview', () => {
  it('shows the counts, the notices and the parse errors', () => {
    render(ImportPreview, { preview: preview() });
    const tile = (label: string) => screen.getByText(label).closest('.stat-tile')!;
    expect(tile('New').textContent).toContain('4');
    expect(tile('Already imported').textContent).toContain('11');
    expect(tile('Before start date').textContent).toContain('6');
    expect(tile('Unmapped accounts').textContent).toContain('1');
    expect(screen.getByText('2 descriptions were rewritten by your Fidelity rules.')).toBeTruthy();
    expect(screen.getByText('Line 19, Amount: not an amount')).toBeTruthy();
    expect(screen.getByText(/Not imported: Savings \(2\)/)).toBeTruthy();
  });

  it('says how each row is classified and where it books', () => {
    render(ImportPreview, { preview: preview() });
    const [ruleRow, seedRow, noneRow, dupRow, heldRow] = bodyRows();
    expect(within(ruleRow).getByText('Codehost · Business › Software · #business')).toBeTruthy();
    expect(within(ruleRow).getByText('rule')).toBeTruthy();
    expect(within(ruleRow).getByText('studio')).toBeTruthy();
    expect(within(seedRow).getByText('suggestion')).toBeTruthy();
    expect(within(seedRow).getByText('In the file: Food & Dining › Groceries')).toBeTruthy();
    expect(within(noneRow).getByText('uncategorized')).toBeTruthy();
    expect(within(dupRow).getByText('Possible duplicate')).toBeTruthy();
    expect(within(heldRow).getByText('studio · needs review')).toBeTruthy();
  });

  it('writes the currency after an amount that is not in dollars', () => {
    render(ImportPreview, {
      preview: preview({
        rows: [
          previewRow({ n: 1, amount: '-40.00', currency: 'PLN' }),
          previewRow({ n: 2, amount: '-12.50' }),
        ],
      }),
    });
    const [zloty, dollar] = bodyRows();
    expect(within(zloty).getByText('-40.00 PLN')).toBeTruthy();
    expect(within(dollar).getByText('-12.50')).toBeTruthy();
  });

  it('filters the rows by state', async () => {
    render(ImportPreview, { preview: preview() });
    expect(bodyRows()).toHaveLength(5);
    await show(/^Needs review/);
    expect(bodyRows()).toHaveLength(1);
    expect(within(bodyRows()[0]).getByText('PRINT SHOP')).toBeTruthy();
    await show(/^Possible duplicates/);
    expect(bodyRows()).toHaveLength(1);
    await show(/^All/);
    expect(bodyRows()).toHaveLength(5);
  });

  it('says when the same file was imported before', () => {
    render(ImportPreview, {
      preview: preview({ previously_imported_at: '2026-12-01T09:00:00Z' }),
    });
    const notice = screen.getByText(/This file was imported on/);
    // The whole instant goes in, not its UTC date sliced off, so the day shown is the reader's.
    expect(notice.querySelector('time')?.getAttribute('datetime')).toBe('2026-12-01T09:00:00Z');
  });
});
