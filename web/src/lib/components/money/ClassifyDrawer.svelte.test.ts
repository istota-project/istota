import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import ClassifyDrawer from './ClassifyDrawer.svelte';
import {
  ApiError,
  previewImportedTransaction,
  reclassifyImportedTransaction,
  type ReclassifyInput,
} from '$lib/money/api';
import { NO_BOOKING, REVIEW_CATEGORIES, REVIEW_TAGS, importedRow } from './reviewFixtures';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  previewImportedTransaction: vi.fn(),
  reclassifyImportedTransaction: vi.fn(),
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

async function pick(dialog: HTMLElement, name: RegExp, option: string) {
  const trigger = within(dialog).getByRole('button', { name });
  await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(trigger);
  const choice = await screen.findByRole('option', { name: option });
  await fireEvent.pointerUp(choice, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(choice);
}

describe('ClassifyDrawer', () => {
  it('shows the entry the row has now, then the one an edit would write', async () => {
    const dialog = mount();
    expect(await within(dialog).findByText(/Expenses:Food:Groceries/)).toBeTruthy();
    expect(previewImportedTransaction).toHaveBeenCalledWith(41, {});
    await fireEvent.input(within(dialog).getByLabelText(/Payee/), {
      target: { value: 'Codehost' },
    });
    await pick(dialog, /^Category/, 'Business › Software');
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
});
