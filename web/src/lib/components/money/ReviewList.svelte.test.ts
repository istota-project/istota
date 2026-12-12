import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import ReviewList from './ReviewList.svelte';
import { importedRow } from './reviewFixtures';

const ROWS = [
  importedRow({
    id: 1,
    description: 'BLUE HERON CAFE 12',
    review_flags: ['model'],
    category_label: 'Food › Restaurants',
    model: {
      category_id: 2,
      tags: [],
      payee: 'Blue Heron Cafe',
      keyword: 'BLUE HERON',
      confidence: 0.82,
      reason: 'A cafe name',
    },
  }),
  importedRow({
    id: 2,
    description: 'CODEHOST INC 4471',
    review_flags: ['model', 'held'],
    payee: 'Codehost',
    tags: ['business'],
    bookings: [
      {
        ledger: 'studio',
        state: 'held',
        entry_id: null,
        posting_account: null,
        contra_account: null,
        booked_at: null,
      },
    ],
  }),
  importedRow({
    id: 3,
    description: 'CORNER GROCER 114',
    review_flags: ['possible_duplicate'],
    duplicate_of: {
      kind: 'monarch',
      id: 900,
      date: '2026-12-02',
      description: 'Corner Grocer',
      amount: '-12.50',
      posted_account: 'Expenses:Food:Groceries',
    },
  }),
  importedRow({
    id: 4,
    description: 'PINE STREET HARDWARE',
    review_flags: ['diverged'],
    bookings: [
      {
        ledger: 'main',
        state: 'diverged',
        entry_id: 'e4',
        posting_account: 'Expenses:Home:Repair',
        contra_account: 'Liabilities:Card:Daily',
        booked_at: '2026-12-03T10:00:00Z',
      },
    ],
  }),
];

const handlers = {
  onAccept: vi.fn(),
  onChange: vi.fn(),
  onRule: vi.fn(),
  onDuplicate: vi.fn(),
  onReset: vi.fn(),
};

beforeEach(() => vi.clearAllMocks());
afterEach(() => cleanup());

function section(name: string) {
  return screen.getByRole('region', { name: new RegExp(`^${name}`) });
}

async function openMenu(description: string) {
  await fireEvent.keyDown(screen.getByLabelText(`More for ${description}`), { key: 'Enter' });
}

describe('ReviewList', () => {
  it('groups rows by flag in the page order, each row once', () => {
    render(ReviewList, { rows: ROWS, ...handlers });
    const titles = screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent?.trim());
    expect(titles).toEqual([
      'Possible duplicates 1',
      'Held for a ledger 1',
      'Classified by the classifier 1',
      'Edited in the ledger 1',
    ]);
    expect(within(section('Held for a ledger')).getByText('CODEHOST INC 4471')).toBeTruthy();
    expect(within(section('Held for a ledger')).getByText(/Held for studio/)).toBeTruthy();
    expect(within(section('Classified by the classifier')).getByText('A cafe name')).toBeTruthy();
    expect(
      within(section('Edited in the ledger')).getByText(
        /Edited in the main ledger; remove it there by hand or reset/,
      ),
    ).toBeTruthy();
  });

  it('books or discards a possible duplicate, and names what it may duplicate', async () => {
    render(ReviewList, { rows: ROWS, ...handlers });
    const dupes = section('Possible duplicates');
    expect(within(dupes).getByText(/May be the same as a Monarch booking/)).toBeTruthy();
    expect(within(dupes).queryByRole('button', { name: 'Accept' })).toBeNull();
    await fireEvent.click(within(dupes).getByRole('button', { name: 'Book it' }));
    expect(handlers.onDuplicate).toHaveBeenCalledWith(ROWS[2], 'book');
    await fireEvent.click(within(dupes).getByRole('button', { name: 'Discard' }));
    expect(handlers.onDuplicate).toHaveBeenLastCalledWith(ROWS[2], 'discard');
  });

  it('accepts one row, or the selected rows together', async () => {
    render(ReviewList, { rows: ROWS, ...handlers });
    await fireEvent.click(
      within(section('Held for a ledger')).getByRole('button', { name: 'Accept' }),
    );
    expect(handlers.onAccept).toHaveBeenCalledWith([2]);
    await fireEvent.click(screen.getByLabelText('Select BLUE HERON CAFE 12'));
    await fireEvent.click(screen.getByLabelText('Select PINE STREET HARDWARE'));
    await fireEvent.click(screen.getByRole('button', { name: 'Accept 2 selected' }));
    expect(handlers.onAccept).toHaveBeenLastCalledWith([1, 4]);
    await fireEvent.click(screen.getByLabelText('Select all'));
    await fireEvent.click(screen.getByRole('button', { name: 'Accept 3 selected' }));
    expect(handlers.onAccept).toHaveBeenLastCalledWith([2, 1, 4]);
  });

  it('opens the classify dialog, the rule editor and the resets from the row menu', async () => {
    render(ReviewList, { rows: ROWS, ...handlers });
    await openMenu('BLUE HERON CAFE 12');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Change…' }));
    expect(handlers.onChange).toHaveBeenCalledWith(ROWS[0]);
    await openMenu('BLUE HERON CAFE 12');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Always do this…' }));
    expect(handlers.onRule).toHaveBeenCalledWith(ROWS[0]);
    await openMenu('PINE STREET HARDWARE');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Reset the ledger entry' }));
    expect(handlers.onReset).toHaveBeenCalledWith(ROWS[3], 'ledger');
  });
});
