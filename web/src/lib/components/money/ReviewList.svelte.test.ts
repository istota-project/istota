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
        reason: 'model_tag',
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
        reason: '',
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
  onBookInto: vi.fn(),
  onLeaveOut: vi.fn(),
  onRemove: vi.fn(),
};

function held(id: number, description: string, reason: 'before_books_from' | 'model_tag') {
  return importedRow({
    id,
    description,
    review_flags: ['held'],
    tags: ['business'],
    bookings: [
      {
        ledger: 'studio',
        state: 'held',
        reason,
        entry_id: null,
        posting_account: null,
        contra_account: null,
        booked_at: null,
      },
    ],
  });
}

const MONARCH_ROWS = [
  importedRow({
    id: 11,
    source: 'monarch-api',
    description: 'HARBOR BAKERY 77',
    review_flags: ['possible_duplicate'],
    review_detail: { possible_duplicate: { kind: 'replaced', id: 12 } },
    duplicate_of: {
      kind: 'replaced',
      id: 12,
      date: '2026-12-04',
      description: 'HARBOR BAKERY 77',
      amount: '-8.25',
    },
  }),
  importedRow({
    id: 12,
    source: 'monarch-api',
    description: 'MERIDIAN MARKET',
    review_flags: ['source_missing'],
    review_detail: { source_missing: { since: '2026-12-10T09:00:00Z' } },
  }),
  importedRow({
    id: 13,
    source: 'monarch-api',
    source_account: 'acct-303',
    source_account_name: 'Example Travel Card',
    account_label: '',
    description: 'SKYLINE AIR 2231',
    review_flags: ['unmapped_account'],
    bookings: [],
  }),
  importedRow({
    id: 14,
    source: 'monarch-api',
    description: 'CODEHOST INC 4470',
    review_flags: ['source_changed'],
    review_detail: {
      source_changed: {
        changes: { amount: { old: '-21.00', new: '-29.00' } },
        reasons: [{ reason: 'legacy_entry', ledger: 'studio' }],
        at: '2026-12-10T09:00:00Z',
      },
    },
  }),
  held(15, 'NIMBUS DESIGN TOOLS 0041', 'before_books_from'),
  held(16, 'TALLY CLOUD HOSTING 61', 'before_books_from'),
];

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
    expect(
      within(section('Held for a ledger')).getByText(/Held for studio: proposed by the classifier/),
    ).toBeTruthy();
    // Accept books a classifier's hold, so there is no Book into beside it.
    expect(
      within(section('Held for a ledger')).queryByRole('button', { name: 'Book into studio' }),
    ).toBeNull();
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

  it('shows the Monarch groups in the page order', () => {
    render(ReviewList, { rows: MONARCH_ROWS, ...handlers });
    const titles = screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent?.trim());
    expect(titles).toEqual([
      'Replaced by Monarch 1',
      'Unmapped account 1',
      'Changed in Monarch 1',
      'Missing from Monarch 1',
      'Held for a ledger 2',
    ]);
  });

  it('uses the re-created row or keeps both', async () => {
    render(ReviewList, { rows: MONARCH_ROWS, ...handlers });
    const replaced = section('Replaced by Monarch');
    expect(within(replaced).getByText(/which Monarch no longer returns/)).toBeTruthy();
    await fireEvent.click(within(replaced).getByRole('button', { name: 'Use the new one' }));
    expect(handlers.onDuplicate).toHaveBeenCalledWith(MONARCH_ROWS[0], 'replace');
    await fireEvent.click(within(replaced).getByRole('button', { name: 'Keep both' }));
    expect(handlers.onDuplicate).toHaveBeenLastCalledWith(MONARCH_ROWS[0], 'book');
  });

  it('removes or keeps a row missing from Monarch', async () => {
    render(ReviewList, { rows: MONARCH_ROWS, ...handlers });
    const missing = section('Missing from Monarch');
    await fireEvent.click(within(missing).getByRole('button', { name: 'Remove it' }));
    expect(handlers.onRemove).toHaveBeenCalledWith(MONARCH_ROWS[1]);
    await fireEvent.click(within(missing).getByRole('button', { name: 'Keep it' }));
    expect(handlers.onAccept).toHaveBeenCalledWith([12]);
  });

  it('names an unmapped account by its Monarch name and offers nothing to accept', () => {
    render(ReviewList, { rows: MONARCH_ROWS, ...handlers });
    const unmapped = section('Unmapped account');
    expect(
      within(unmapped).getByText(/On Example Travel Card, which no import account/),
    ).toBeTruthy();
    expect(within(unmapped).queryByRole('button', { name: 'Accept' })).toBeNull();
    expect(screen.queryByLabelText('Select SKYLINE AIR 2231')).toBeNull();
  });

  it('says what Monarch changed and why the ledger is left to the user', () => {
    render(ReviewList, { rows: MONARCH_ROWS, ...handlers });
    const changed = section('Changed in Monarch');
    expect(within(changed).getByText('Amount: -21.00 → -29.00')).toBeTruthy();
    expect(
      within(changed).getByText('Booked by the old Monarch sync; correct studio by hand.'),
    ).toBeTruthy();
  });

  it('books a held row into its ledger or leaves it out, one or several at a time', async () => {
    render(ReviewList, { rows: MONARCH_ROWS, ...handlers });
    const heldGroup = section('Held for a ledger');
    expect(
      within(heldGroup).getAllByText(/Held for studio: dated just before studio's cutover/),
    ).toHaveLength(2);
    await fireEvent.click(
      within(heldGroup).getAllByRole('button', { name: 'Book into studio' })[0],
    );
    expect(handlers.onBookInto).toHaveBeenCalledWith([15], 'studio');
    await fireEvent.click(
      within(heldGroup).getAllByRole('button', { name: 'Leave out of studio' })[1],
    );
    expect(handlers.onLeaveOut).toHaveBeenCalledWith([16], 'studio');
    await fireEvent.click(screen.getByLabelText('Select NIMBUS DESIGN TOOLS 0041'));
    await fireEvent.click(screen.getByLabelText('Select TALLY CLOUD HOSTING 61'));
    await fireEvent.click(screen.getByRole('button', { name: 'Book 2 into studio' }));
    expect(handlers.onBookInto).toHaveBeenLastCalledWith([15, 16], 'studio');
    await fireEvent.click(screen.getByRole('button', { name: 'Leave 2 out of studio' }));
    expect(handlers.onLeaveOut).toHaveBeenLastCalledWith([15, 16], 'studio');
  });

  it('offers Keep in or Leave out for an entry booked before the cutover', async () => {
    const booked = importedRow({
      id: 21,
      description: 'EXAMPLE HOSTING 9',
      review_flags: ['held'],
      tags: ['business'],
      bookings: [
        {
          ledger: 'studio',
          state: 'booked',
          reason: 'before_books_from',
          entry_id: 'abc123',
          posting_account: 'Expenses:Software',
          contra_account: 'Liabilities:Studio:Card',
          booked_at: '2026-12-01T00:00:00Z',
        },
      ],
    });
    render(ReviewList, { rows: [booked], ...handlers });
    const heldGroup = section('Held for a ledger');
    expect(
      within(heldGroup).getByText("Booked in studio, though dated before studio's cutover."),
    ).toBeTruthy();
    await fireEvent.click(within(heldGroup).getByRole('button', { name: 'Keep in studio' }));
    expect(handlers.onBookInto).toHaveBeenLastCalledWith([21], 'studio');
    await fireEvent.click(within(heldGroup).getByRole('button', { name: 'Leave out of studio' }));
    expect(handlers.onLeaveOut).toHaveBeenLastCalledWith([21], 'studio');
  });
});
