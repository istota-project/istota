import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import ClassifyDrawer from './ClassifyDrawer.svelte';
import {
  ApiError,
  bookImportedInto,
  previewImportedTransaction,
  reclassifyImportedTransaction,
  type ReclassifyInput,
} from '$lib/money/api';
import { NO_BOOKING, REVIEW_CATEGORIES, REVIEW_TAGS, importedRow } from './reviewFixtures';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  previewImportedTransaction: vi.fn(),
  reclassifyImportedTransaction: vi.fn(),
  bookImportedInto: vi.fn(),
  createCategory: vi.fn(),
}));
vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifySuccess: vi.fn(),
  notifyWarning: vi.fn(),
}));

const ROW = importedRow({
  id: 41,
  description: 'CODEHOST INC 4471',
  amount: '-21.00',
  category_id: 1,
  category_label: 'Food › Groceries',
});

const onSaved = vi.fn();
const onCancel = vi.fn();

function entryFor(changes: ReclassifyInput) {
  const account =
    changes.category_id === 12 ? 'Expenses:Business:Software' : 'Expenses:Food:Groceries';
  const payee = changes.payee ?? 'CODEHOST INC 4471';
  return `2026-12-03 * "${payee}" "Imported transaction"\n  ${account}  21.00 USD\n  Liabilities:Card:Daily`;
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(previewImportedTransaction).mockImplementation(async (_id, changes) => ({
    status: 'ok',
    classification: {
      payee: changes.payee ?? null,
      category_id: changes.category_id ?? 1,
      category_label: null,
      tags: changes.tags ?? [],
      notes: null,
      skip: false,
      skip_ledgers: changes.skip_ledgers ?? [],
    },
    waiting_duplicate: false,
    ledgers: (changes.skip_ledgers ?? []).includes('main')
      ? []
      : [
          {
            ledger: 'main',
            action: Object.keys(changes).length > 0 ? 'replace' : 'append',
            reason: '',
            entry: entryFor(changes),
            posting_account: null,
            contra_account: null,
          },
        ],
    removed_from: (changes.skip_ledgers ?? []).includes('main') ? ['main'] : [],
    archived: [],
    missing: [],
  }));
});

afterEach(() => cleanup());

function mount() {
  render(ClassifyDrawer, {
    transaction: ROW,
    categories: REVIEW_CATEGORIES,
    tags: REVIEW_TAGS,
    ledgers: ['Main', 'studio'],
    onSaved,
    onCancel,
  });
  return screen.getByRole('dialog', { name: 'Classify transaction' });
}

function categoryField(dialog: HTMLElement): HTMLInputElement {
  return within(dialog).getByRole('combobox', { name: /^Category/ }) as HTMLInputElement;
}

async function pickCategory(dialog: HTMLElement, typed: string, option: string) {
  const input = categoryField(dialog);
  await fireEvent.focus(input);
  await fireEvent.input(input, { target: { value: typed } });
  await fireEvent.mouseDown(await screen.findByRole('option', { name: option }));
}

const optionNames = () => screen.getAllByRole('option').map((o) => (o.textContent ?? '').trim());

describe('ClassifyDrawer', () => {
  it("shows the classifier's reason in full, which a phone's review list cuts short", () => {
    const reason = 'A code hosting subscription, matching Software; the business tag applies.';
    render(ClassifyDrawer, {
      transaction: importedRow({
        ...ROW,
        model: {
          category_id: 12,
          tags: [],
          payee: null,
          keyword: null,
          confidence: 0.8,
          reason,
        },
      }),
      categories: REVIEW_CATEGORIES,
      tags: REVIEW_TAGS,
      ledgers: ['Main'],
      onSaved,
      onCancel,
    });
    const dialog = screen.getByRole('dialog', { name: 'Classify transaction' });
    expect(within(dialog).getByText(reason)).toBeTruthy();
  });

  it('shows no classifier line for a row the classifier never answered', () => {
    const dialog = mount();
    expect(within(dialog).queryByText(/^Classifier/)).toBeNull();
  });

  it('says which ledgers the transaction is in now, and follows a Book into', async () => {
    const studio = (state: 'excluded' | 'booked') => ({
      ledger: 'studio',
      state,
      reason: state === 'excluded' ? ('before_books_from' as const) : ('' as const),
      entry_id: state === 'booked' ? 'entry-2' : null,
      posting_account: null,
      contra_account: null,
      booked_at: null,
    });
    const row = importedRow({ ...ROW, bookings: [...ROW.bookings, studio('excluded')] });
    vi.mocked(previewImportedTransaction).mockResolvedValue({
      status: 'ok',
      classification: {
        payee: null,
        category_id: 1,
        category_label: null,
        tags: [],
        notes: null,
        skip: false,
        skip_ledgers: [],
      },
      waiting_duplicate: false,
      ledgers: [
        {
          ledger: 'studio',
          action: 'excluded',
          reason: 'before_books_from',
          entry: null,
          posting_account: null,
          contra_account: null,
        },
      ],
      removed_from: [],
      archived: [],
      missing: [],
    });
    vi.mocked(bookImportedInto).mockResolvedValue({
      status: 'ok',
      transactions: [importedRow({ ...row, bookings: [...ROW.bookings, studio('booked')] })],
      booking: { ...NO_BOOKING, appended: 1 },
    });
    render(ClassifyDrawer, {
      transaction: row,
      categories: REVIEW_CATEGORIES,
      tags: REVIEW_TAGS,
      ledgers: ['main', 'studio'],
      onSaved,
      onCancel,
    });
    const present = screen.getByRole('group', { name: 'In ledgers' });
    expect(within(present).getByText('main: booked')).toBeTruthy();
    expect(within(present).getByText('studio: left out')).toBeTruthy();
    await fireEvent.click(await screen.findByRole('button', { name: 'Book into studio' }));
    await waitFor(() => expect(within(present).getByText('studio: booked')).toBeTruthy());
  });

  it('shows the entry the row has now, then the one an edit would write', async () => {
    const dialog = mount();
    expect(await within(dialog).findByText(/Expenses:Food:Groceries/)).toBeTruthy();
    expect(previewImportedTransaction).toHaveBeenCalledWith(41, {});
    await fireEvent.input(within(dialog).getByLabelText(/Payee/), {
      target: { value: 'Codehost' },
    });
    await pickCategory(dialog, 'soft', 'Business › Software');
    await waitFor(() =>
      expect(within(dialog).getByText(/"Codehost"/).textContent).toContain(
        'Expenses:Business:Software',
      ),
    );
    expect(previewImportedTransaction).toHaveBeenLastCalledWith(41, {
      payee: 'Codehost',
      category_id: 12,
    });
    expect(within(dialog).getByText('rewritten')).toBeTruthy();
  });

  it('searches the categories by typing, and leaving the field keeps a real one', async () => {
    const dialog = mount();
    const input = categoryField(dialog);
    expect(input.value).toBe('Food › Groceries');
    await fireEvent.focus(input);
    expect(optionNames()).toEqual([
      'No category',
      'Food › Groceries',
      'Business › Software',
      'Income › Salary',
      'New category…',
    ]);

    await fireEvent.input(input, { target: { value: 'busi soft' } });
    expect(optionNames()).toEqual(['Business › Software', 'New category…']);
    await fireEvent.input(input, { target: { value: 'income:sal' } });
    expect(optionNames()).toEqual(['Income › Salary', 'New category…']);

    await fireEvent.input(input, { target: { value: 'nothing like it' } });
    await fireEvent.blur(input);
    expect(input.value).toBe('Food › Groceries');

    await fireEvent.input(input, { target: { value: 'income › salary' } });
    await fireEvent.blur(input);
    await waitFor(() =>
      expect(previewImportedTransaction).toHaveBeenLastCalledWith(41, { category_id: 22 }),
    );
    expect(input.value).toBe('Income › Salary');
  });

  it('sends only what changed, and hands the saved row back', async () => {
    const saved = importedRow({ ...ROW, payee: 'Codehost', class_method: 'user' });
    vi.mocked(reclassifyImportedTransaction).mockResolvedValue({
      status: 'ok',
      transaction: saved,
      booking: { ...NO_BOOKING, replaced: 1 },
    });
    const dialog = mount();
    const save = within(dialog).getByRole('button', { name: 'Save' });
    expect(save).toHaveProperty('disabled', true);
    await fireEvent.input(within(dialog).getByLabelText(/Payee/), {
      target: { value: 'Codehost' },
    });
    await fireEvent.click(within(dialog).getByLabelText("Don't book in studio"));
    await fireEvent.click(save);
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(saved));
    expect(reclassifyImportedTransaction).toHaveBeenCalledWith(41, {
      payee: 'Codehost',
      skip_ledgers: ['studio'],
    });
  });

  it('saves a category change and hands the saved row on to make a rule', async () => {
    const saved = importedRow({ ...ROW, category_id: 12, class_method: 'user' });
    vi.mocked(reclassifyImportedTransaction).mockResolvedValue({
      status: 'ok',
      transaction: saved,
      booking: NO_BOOKING,
    });
    const onMakeRule = vi.fn();
    render(ClassifyDrawer, {
      transaction: ROW,
      categories: REVIEW_CATEGORIES,
      tags: REVIEW_TAGS,
      ledgers: ['main'],
      onSaved,
      onCancel,
      onMakeRule,
    });
    const dialog = screen.getByRole('dialog', { name: 'Classify transaction' });
    expect(within(dialog).getByRole('button', { name: 'Make a rule…' })).toBeTruthy();
    await pickCategory(dialog, 'soft', 'Business › Software');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save and make a rule…' }));
    await waitFor(() => expect(onMakeRule).toHaveBeenCalledWith(saved, true));
    expect(reclassifyImportedTransaction).toHaveBeenCalledWith(41, { category_id: 12 });
    expect(onSaved).not.toHaveBeenCalled();
  });

  it('makes a rule from the row as it is when nothing was changed', async () => {
    const onMakeRule = vi.fn();
    render(ClassifyDrawer, {
      transaction: ROW,
      categories: REVIEW_CATEGORIES,
      tags: REVIEW_TAGS,
      ledgers: ['main'],
      onSaved,
      onCancel,
      onMakeRule,
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Make a rule…' }));
    expect(onMakeRule).toHaveBeenCalledWith(ROW, false);
    expect(reclassifyImportedTransaction).not.toHaveBeenCalled();
  });

  it('offers no rule without a caller to take it, or without a category', async () => {
    const dialog = mount();
    expect(within(dialog).queryByRole('button', { name: /make a rule/i })).toBeNull();
    cleanup();
    render(ClassifyDrawer, {
      transaction: importedRow({ ...ROW, category_id: null, category_label: null }),
      categories: REVIEW_CATEGORIES,
      tags: REVIEW_TAGS,
      ledgers: ['main'],
      onSaved,
      onCancel,
      onMakeRule: vi.fn(),
    });
    expect(screen.queryByRole('button', { name: /make a rule/i })).toBeNull();
  });

  it("shows the source's payee as what an empty Payee books", () => {
    render(ClassifyDrawer, {
      transaction: importedRow({ ...ROW, payee: null, src_payee: 'Codehost' }),
      categories: REVIEW_CATEGORIES,
      tags: REVIEW_TAGS,
      ledgers: ['main'],
      onSaved,
      onCancel,
    });
    expect(screen.getByLabelText(/Payee/).getAttribute('placeholder')).toBe('Codehost');
  });

  it('keeps a ledger out of the preview when it is not to be booked there', async () => {
    const dialog = mount();
    await within(dialog).findByText(/Expenses:Food:Groceries/);
    await fireEvent.click(within(dialog).getByLabelText("Don't book in main"));
    expect(await within(dialog).findByText('Removed from main.')).toBeTruthy();
  });

  it('reports a refused field beside it and stays open', async () => {
    vi.mocked(reclassifyImportedTransaction).mockRejectedValue(
      new ApiError(400, {
        status: 'error',
        error: 'payee must be 80 characters or fewer',
        field: 'payee',
      }),
    );
    const dialog = mount();
    await fireEvent.input(within(dialog).getByLabelText(/Payee/), {
      target: { value: 'x'.repeat(90) },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    expect(await within(dialog).findByText('payee must be 80 characters or fewer')).toBeTruthy();
    expect(onSaved).not.toHaveBeenCalled();
  });

  it('shows the old sync entry and a left-out ledger read-only, and books into it', async () => {
    const preview = {
      status: 'ok',
      classification: {
        payee: null,
        category_id: 1,
        category_label: null,
        tags: [],
        notes: null,
        skip: false,
        skip_ledgers: [],
      },
      waiting_duplicate: false,
      ledgers: [
        {
          ledger: 'main',
          action: 'legacy' as const,
          reason: '' as const,
          entry: null,
          posting_account: 'Expenses:Software',
          contra_account: 'Liabilities:Card:Daily',
        },
        {
          ledger: 'studio',
          action: 'excluded' as const,
          reason: 'before_books_from' as const,
          entry: null,
          posting_account: null,
          contra_account: null,
        },
      ],
      removed_from: [],
      archived: [],
      missing: [],
    };
    vi.mocked(previewImportedTransaction).mockResolvedValue(preview);
    const booked = importedRow({ ...ROW, book_into: ['studio'] });
    vi.mocked(bookImportedInto).mockResolvedValue({
      status: 'ok',
      transactions: [booked],
      booking: { ...NO_BOOKING, appended: 1 },
    });
    const onBooked = vi.fn();
    render(ClassifyDrawer, {
      transaction: ROW,
      categories: REVIEW_CATEGORIES,
      tags: REVIEW_TAGS,
      ledgers: ['main', 'studio'],
      onSaved,
      onCancel,
      onBooked,
    });
    const dialog = screen.getByRole('dialog', { name: 'Classify transaction' });
    expect(
      await within(dialog).findByText(/Booked by the old Monarch sync to Expenses:Software/),
    ).toBeTruthy();
    expect(
      within(dialog).getByText(/Before studio's cutover, so it is left out there/),
    ).toBeTruthy();
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Book into studio' }));
    await waitFor(() => expect(onBooked).toHaveBeenCalledWith(booked));
    expect(bookImportedInto).toHaveBeenCalledWith(41, 'studio');
    expect(onSaved).not.toHaveBeenCalled();
  });
});
