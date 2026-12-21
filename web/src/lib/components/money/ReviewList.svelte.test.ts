import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import ReviewList from './ReviewList.svelte';
import { REVIEW_TAGS, importedRow } from './reviewFixtures';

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
    model: {
      category_id: 2,
      tags: [],
      payee: null,
      keyword: null,
      confidence: 0.9,
      reason: 'An airline fare on a travel card',
    },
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

function titles() {
  return screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent?.trim());
}

/** A group's card, found by its title. */
function section(name: string) {
  const heading = screen.getByRole('heading', { level: 2, name: new RegExp(`^${name} · `) });
  return heading.closest('section') as HTMLElement;
}

async function openMenu(description: string) {
  await fireEvent.keyDown(screen.getByLabelText(`More for ${description}`), { key: 'Enter' });
}

async function pick(description: string, item: string) {
  await openMenu(description);
  await fireEvent.click(await screen.findByRole('menuitem', { name: item }));
}

async function menuItems(description: string): Promise<string[]> {
  await openMenu(description);
  await screen.findAllByRole('menuitem');
  const items = screen.getAllByRole('menuitem').map((el) => el.textContent?.trim() ?? '');
  await fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
  return items;
}

describe('ReviewList', () => {
  it('groups rows by flag in the page order, each row once', () => {
    render(ReviewList, { rows: ROWS, ...handlers });
    expect(titles()).toEqual([
      'Possible duplicates · 1',
      'Held for a ledger · 1',
      'Classified by the classifier · 1',
      'Edited in the ledger · 1',
    ]);
    for (const row of ROWS) expect(screen.getAllByText(row.description)).toHaveLength(1);
    const heldGroup = section('Held for a ledger');
    expect(within(heldGroup).getByText(/These wait before booking into a ledger/)).toBeTruthy();
    // The payee leads, with the bank's description under it.
    expect(within(heldGroup).getByText('Codehost')).toBeTruthy();
    expect(within(heldGroup).getByText('CODEHOST INC 4471')).toBeTruthy();
    expect(within(heldGroup).getByText(/Held for studio: proposed by the classifier/)).toBeTruthy();
    // Accept books a classifier's hold, so Accept stays the row's button.
    expect(within(heldGroup).getByRole('button', { name: 'Accept' })).toBeTruthy();
    expect(within(heldGroup).queryByRole('button', { name: 'Book into studio' })).toBeNull();
    expect(
      within(section('Classified by the classifier')).getByLabelText(
        "Classifier's note on BLUE HERON CAFE 12",
      ),
    ).toBeTruthy();
    expect(
      within(section('Edited in the ledger')).getByText('Edited in main by hand.'),
    ).toBeTruthy();
  });

  it('shows the category by its last segment, its tags and the source category', () => {
    const rows = [
      importedRow({
        id: 31,
        description: 'EXAMPLE PAYROLL',
        review_flags: ['model'],
        category_id: 22,
        category_label: 'Income › Salary',
        tags: ['business'],
      }),
      importedRow({ id: 32, description: 'EXAMPLE KIOSK', review_flags: ['uncategorized'] }),
      importedRow({ id: 33, description: 'EXAMPLE SKIPPED', review_flags: ['model'], skip: true }),
    ];
    render(ReviewList, {
      rows,
      categoryKinds: { 22: 'income' },
      tags: [{ ...REVIEW_TAGS[0], name: 'business', color: 'success' }],
      ...handlers,
    });
    const chip = screen.getByText('Salary');
    expect(chip.getAttribute('title')).toBe('Income › Salary');
    expect(chip.classList.contains('tone-income')).toBe(true);
    expect(screen.getByText('#business').classList.contains('badge-success')).toBe(true);
    expect(screen.getAllByText('Fidelity: Food & Dining › Groceries')).toHaveLength(3);
    expect(screen.getByText('No category').classList.contains('tone-none')).toBe(true);
    expect(screen.getByText('Not imported').classList.contains('tone-skipped')).toBe(true);
  });

  it('writes a date short, with the year only when it is not this one', () => {
    const year = new Date().getFullYear();
    const rows = [
      importedRow({
        id: 41,
        description: 'THIS YEAR',
        review_flags: ['model'],
        date: `${year}-11-20`,
      }),
      importedRow({ id: 42, description: 'LONG AGO', review_flags: ['model'], date: '2019-11-20' }),
    ];
    render(ReviewList, { rows, ...handlers });
    const recent = screen.getByTitle(`${year}-11-20`);
    expect(recent.textContent).not.toContain(String(year));
    expect(recent.textContent).toMatch(/20/);
    expect(screen.getByTitle('2019-11-20').textContent).toContain('2019');
  });

  it('books a possible duplicate, or discards it from the menu, and names what it may duplicate', async () => {
    render(ReviewList, { rows: ROWS, ...handlers });
    const dupes = section('Possible duplicates');
    expect(
      within(dupes).getByText(/Same as a Monarch booking\? 2026-12-02 · Corner Grocer · -12.50/),
    ).toBeTruthy();
    expect(within(dupes).queryByRole('button', { name: 'Accept' })).toBeNull();
    await fireEvent.click(within(dupes).getByRole('button', { name: 'Book it' }));
    expect(handlers.onDuplicate).toHaveBeenCalledWith(ROWS[2], 'book');
    await pick('CORNER GROCER 114', 'Discard, it is a duplicate');
    expect(handlers.onDuplicate).toHaveBeenLastCalledWith(ROWS[2], 'discard');
  });

  it('accepts one row, or the selected rows together', async () => {
    render(ReviewList, { rows: ROWS, ...handlers });
    await fireEvent.click(
      within(section('Held for a ledger')).getByRole('button', { name: 'Accept' }),
    );
    expect(handlers.onAccept).toHaveBeenCalledWith([2]);
    expect(screen.getByLabelText('Select all')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^Accept \d/ })).toBeNull();
    await fireEvent.click(screen.getByLabelText('Select BLUE HERON CAFE 12'));
    await fireEvent.click(screen.getByLabelText('Select PINE STREET HARDWARE'));
    expect(screen.getByLabelText('2 selected')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Accept 2' }));
    expect(handlers.onAccept).toHaveBeenLastCalledWith([1, 4]);
    await fireEvent.click(screen.getByLabelText('2 selected'));
    await fireEvent.click(screen.getByRole('button', { name: 'Accept 3' }));
    expect(handlers.onAccept).toHaveBeenLastCalledWith([2, 1, 4]);
  });

  it('opens the classify dialog, the rule editor and the resets from the row menu', async () => {
    render(ReviewList, { rows: ROWS, ...handlers });
    await pick('BLUE HERON CAFE 12', 'Change category…');
    expect(handlers.onChange).toHaveBeenCalledWith(ROWS[0]);
    await pick('BLUE HERON CAFE 12', 'Always do this…');
    expect(handlers.onRule).toHaveBeenCalledWith(ROWS[0]);
    await pick('BLUE HERON CAFE 12', 'Reset to rules');
    expect(handlers.onReset).toHaveBeenCalledWith(ROWS[0], 'rules');
    await pick('PINE STREET HARDWARE', 'Reset the ledger entry');
    expect(handlers.onReset).toHaveBeenLastCalledWith(ROWS[3], 'ledger');
  });

  it('offers no reset on a possible duplicate', async () => {
    render(ReviewList, { rows: ROWS, ...handlers });
    expect(await menuItems('CORNER GROCER 114')).toEqual([
      'Discard, it is a duplicate',
      'Change category…',
      'Always do this…',
    ]);
  });

  it('narrows to one group, and falls back to all once that group empties', async () => {
    const view = render(ReviewList, { rows: ROWS, ...handlers });
    expect(screen.getByRole('radio', { name: 'All 4' })).toBeTruthy();
    await fireEvent.click(screen.getByRole('radio', { name: 'Held for a ledger 1' }));
    expect(titles()).toEqual(['Held for a ledger · 1']);
    await view.rerender({ rows: ROWS.filter((r) => r.id !== 2) });
    expect(titles()).toEqual([
      'Possible duplicates · 1',
      'Classified by the classifier · 1',
      'Edited in the ledger · 1',
    ]);
  });

  it('shows no filter when there is only one group', () => {
    render(ReviewList, { rows: [ROWS[0]], ...handlers });
    expect(screen.queryByRole('radio')).toBeNull();
  });

  it('shows the Monarch groups in the page order', () => {
    render(ReviewList, { rows: MONARCH_ROWS, ...handlers });
    expect(titles()).toEqual([
      'Replaced by Monarch · 1',
      'Unmapped account · 1',
      'Changed in Monarch · 1',
      'Missing from Monarch · 1',
      'Held for a ledger · 2',
    ]);
  });

  it('uses the re-created row, or keeps both from the menu', async () => {
    render(ReviewList, { rows: MONARCH_ROWS, ...handlers });
    const replaced = section('Replaced by Monarch');
    expect(within(replaced).getByText(/which Monarch no longer returns/)).toBeTruthy();
    await fireEvent.click(within(replaced).getByRole('button', { name: 'Use the new one' }));
    expect(handlers.onDuplicate).toHaveBeenCalledWith(MONARCH_ROWS[0], 'replace');
    await pick('HARBOR BAKERY 77', 'Keep both');
    expect(handlers.onDuplicate).toHaveBeenLastCalledWith(MONARCH_ROWS[0], 'book');
  });

  it('keeps a row missing from Monarch, or removes it from the menu', async () => {
    render(ReviewList, { rows: MONARCH_ROWS, ...handlers });
    const missing = section('Missing from Monarch');
    await fireEvent.click(within(missing).getByRole('button', { name: 'Keep it' }));
    expect(handlers.onAccept).toHaveBeenCalledWith([12]);
    await pick('MERIDIAN MARKET', 'Remove it everywhere');
    expect(handlers.onRemove).toHaveBeenCalledWith(MONARCH_ROWS[1]);
  });

  it('names an unmapped account by its Monarch name and offers nothing to accept', async () => {
    render(ReviewList, { rows: MONARCH_ROWS, ...handlers });
    const unmapped = section('Unmapped account');
    expect(within(unmapped).getByText('Example Travel Card')).toBeTruthy();
    // No decision: the row has its classifier note and its menu, nothing else.
    expect(
      within(unmapped)
        .getAllByRole('button')
        .map((b) => b.getAttribute('aria-label')),
    ).toEqual(["Classifier's note on SKYLINE AIR 2231", 'More for SKYLINE AIR 2231']);
    expect(screen.queryByLabelText('Select SKYLINE AIR 2231')).toBeNull();
    expect(await menuItems('SKYLINE AIR 2231')).not.toContain('Accept');
  });

  it('lays out a group with no checkboxes without the pick column, and a row with no button without its line', () => {
    render(ReviewList, { rows: [...ROWS, ...MONARCH_ROWS], ...handlers });
    const table = (name: string) => section(name).querySelector('table') as HTMLElement;
    expect(table('Unmapped account').classList.contains('no-pick')).toBe(true);
    expect(table('Possible duplicates').classList.contains('no-pick')).toBe(true);
    expect(table('Classified by the classifier').classList.contains('no-pick')).toBe(false);
    expect(table('Held for a ledger').classList.contains('no-pick')).toBe(false);

    const row = (description: string) =>
      screen.getAllByText(description)[0].closest('tr') as HTMLElement;
    // The menu has its own cell, so a phone can put it beside the amount.
    const menu = screen.getByLabelText('More for SKYLINE AIR 2231');
    expect(menu.closest('td')?.classList.contains('col-menu')).toBe(true);
    expect(row('SKYLINE AIR 2231').classList.contains('no-primary')).toBe(true);
    const accept = within(row('BLUE HERON CAFE 12')).getByRole('button', { name: 'Accept' });
    expect(accept.closest('td')?.classList.contains('col-act')).toBe(true);
    expect(row('BLUE HERON CAFE 12').classList.contains('no-primary')).toBe(false);
  });

  it("keeps the classifier's note behind its button until it is asked for", async () => {
    render(ReviewList, { rows: [...ROWS, ...MONARCH_ROWS], ...handlers });
    const unmapped = section('Unmapped account');
    const note = within(unmapped).getByLabelText("Classifier's note on SKYLINE AIR 2231");
    expect(note.getAttribute('aria-expanded')).toBe('false');
    expect(within(unmapped).queryByText('An airline fare on a travel card')).toBeNull();

    await fireEvent.click(note);
    expect(note.getAttribute('aria-expanded')).toBe('true');
    expect(within(unmapped).getByText('An airline fare on a travel card')).toBeTruthy();
    // One row's note opens alone.
    expect(screen.queryByText('A cafe name')).toBeNull();

    await fireEvent.click(note);
    expect(within(unmapped).queryByText('An airline fare on a travel card')).toBeNull();
    // A row the classifier never answered has no note to open.
    expect(screen.queryByLabelText("Classifier's note on MERIDIAN MARKET")).toBeNull();
  });

  it('draws the category as text and the tags as the only pills beside it', () => {
    render(ReviewList, { rows: ROWS, tags: REVIEW_TAGS, ...handlers });
    const held = section('Held for a ledger');
    const tag = within(held).getByText('#business');
    const category = tag.closest('.cat-line')?.querySelector('.category');
    expect(category?.classList.contains('badge')).toBe(false);
    expect(tag.classList.contains('badge')).toBe(true);
  });

  it('says what Monarch changed and why the ledger is left to the user', () => {
    render(ReviewList, { rows: MONARCH_ROWS, ...handlers });
    const changed = section('Changed in Monarch');
    expect(within(changed).getByText('Amount: -21.00 → -29.00')).toBeTruthy();
    expect(
      within(changed).getByText('Booked by the old Monarch sync; correct studio by hand.'),
    ).toBeTruthy();
    expect(within(changed).getByText('Monarch: Food & Dining › Groceries')).toBeTruthy();
  });

  it('accepts a held row with the one Accept, or leaves it out, one or several at a time', async () => {
    render(ReviewList, { rows: MONARCH_ROWS, ...handlers });
    const heldGroup = section('Held for a ledger');
    expect(
      within(heldGroup).getAllByText(/Held for studio: dated just before studio's cutover/),
    ).toHaveLength(2);
    // The line says where it goes; Accept is the one button, and nothing offers Book into.
    expect(within(heldGroup).queryByRole('button', { name: 'Book into studio' })).toBeNull();
    await fireEvent.click(within(heldGroup).getAllByRole('button', { name: 'Accept' })[0]);
    expect(handlers.onAccept).toHaveBeenCalledWith([15]);
    expect(await menuItems('TALLY CLOUD HOSTING 61')).not.toContain('Book into studio');
    await pick('TALLY CLOUD HOSTING 61', 'Leave out of studio');
    expect(handlers.onLeaveOut).toHaveBeenCalledWith([16], 'studio');
    await fireEvent.click(screen.getByLabelText('Select NIMBUS DESIGN TOOLS 0041'));
    await fireEvent.click(screen.getByLabelText('Select TALLY CLOUD HOSTING 61'));
    expect(screen.queryByRole('button', { name: 'Book 2 into studio' })).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Accept 2' }));
    expect(handlers.onAccept).toHaveBeenLastCalledWith([15, 16]);
    // The page clears the selection once an action lands; here it stays.
    await fireEvent.click(screen.getByRole('button', { name: 'Leave 2 out of studio' }));
    expect(handlers.onLeaveOut).toHaveBeenLastCalledWith([15, 16], 'studio');
  });

  it('offers Accept or Leave out for an entry booked before the cutover', async () => {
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
    await fireEvent.click(within(heldGroup).getByRole('button', { name: 'Accept' }));
    expect(handlers.onAccept).toHaveBeenLastCalledWith([21]);
    expect(await menuItems('EXAMPLE HOSTING 9')).toEqual([
      'Leave out of studio',
      'Change category…',
      'Always do this…',
      'Reset to rules',
    ]);
    await pick('EXAMPLE HOSTING 9', 'Leave out of studio');
    expect(handlers.onLeaveOut).toHaveBeenLastCalledWith([21], 'studio');
  });
});

describe('ReviewList splits', () => {
  const booked = (ledger: string, account: string, amount: string) => ({
    ledger,
    state: 'booked' as const,
    reason: '' as const,
    entry_id: `entry-${ledger}`,
    posting_account: account,
    contra_account: 'Liabilities:Card:Daily',
    booked_at: '2026-12-03T10:00:00Z',
    postings: [{ account, amount }],
    amount,
  });

  it('marks a split row and says how much of the whole a ledger taking a share books', () => {
    const phone = importedRow({
      id: 31,
      description: 'BRIGHTLINE WIRELESS 0112',
      amount: '-80.00',
      review_flags: ['model'],
      category_label: 'Bills › Phone',
      splits: [{ percent: '50', tags: ['business'] }, { rest: true }],
      bookings: [
        booked('main', 'Expenses:Bills:Phone', '80.00'),
        booked('studio', 'Expenses:Phone', '40.00'),
      ],
    });
    render(ReviewList, { rows: [phone], ...handlers });
    expect(screen.getByText('Split')).toBeTruthy();
    expect(screen.getByText('studio: 40.00 of 80.00')).toBeTruthy();
    expect(screen.queryByText(/^main: /)).toBeNull();
    expect(screen.queryByText(/Expenses:/)).toBeNull();
  });

  it('shows no split marks on a row booked whole', () => {
    render(ReviewList, { rows: [ROWS[0]], ...handlers });
    expect(screen.queryByText('Split')).toBeNull();
    expect(screen.queryByText(/^main: /)).toBeNull();
  });

  it('groups a split that no longer fits and opens it to change the split', async () => {
    const outgrown = importedRow({
      id: 32,
      description: 'HARBORLINE WAREHOUSE 0466',
      amount: '-35.00',
      review_flags: ['split_unfit'],
      review_detail: { split_unfit: { total: '35.00', fixed: '40.00' } },
      splits: [{ amount: '40.00', category_id: 1 }, { rest: true }],
    });
    render(ReviewList, { rows: [outgrown, ROWS[0]], ...handlers });
    const group = section('Split does not fit');
    expect(
      within(group).getByText("The split's shares take 40.00 of a 35.00 transaction."),
    ).toBeTruthy();
    expect(within(group).queryByRole('checkbox')).toBeNull();
    await fireEvent.click(within(group).getByRole('button', { name: 'Change the split' }));
    expect(handlers.onChange).toHaveBeenLastCalledWith(outgrown);
  });
});
