import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import RuleApplyOffer from './RuleApplyOffer.svelte';
import {
  ApiError,
  applyTransactionRule,
  type RuleApplyChange,
  type TransactionRule,
} from '$lib/money/api';
import { notifySuccess } from '@minot/ui/stores/notices';
import { NO_BOOKING, ruleApplyResult } from './reviewFixtures';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  applyTransactionRule: vi.fn(),
}));
vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifySuccess: vi.fn(),
  notifyWarning: vi.fn(),
}));

const RULE = {
  id: 31,
  name: '',
  source: 'fidelity-fullview-csv',
  actions: [{ type: 'tags', add: ['business'] }],
} as TransactionRule;

function change(id: number, over: Partial<RuleApplyChange> = {}): RuleApplyChange {
  return {
    id,
    date: '2026-12-02',
    description: `CODEHOST INC ${id}`,
    amount: '-21.00',
    source: 'fidelity-fullview-csv',
    user: false,
    kinds: ['category_changed', 'payee_changed', 'tag_added'],
    before: { category_id: 1, category_label: 'Food › Groceries', tags: [], payee: null },
    after: {
      category_id: 12,
      category_label: 'Business › Software',
      tags: ['business'],
      payee: 'Codehost',
    },
    notes: { before: null, after: null },
    bookings: [],
    ...over,
  };
}

const onClose = vi.fn();

beforeEach(() => vi.clearAllMocks());
afterEach(() => cleanup());

describe('RuleApplyOffer', () => {
  it('lists the dry run, applies with its token and closes as applied', async () => {
    vi.mocked(applyTransactionRule).mockImplementation(async (_id, opts) =>
      ruleApplyResult({
        dry_run: opts.dryRun,
        in_scope: 9,
        changed: 1,
        token: 'tok-9',
        summary: { ...ruleApplyResult().summary, tag_added: 1, booking_moved: { studio: 1 } },
        changes: [
          change(4, {
            bookings: [
              {
                ledger: 'studio',
                before: null,
                after: { posting: 'Expenses:Software', contra: 'Assets:Card' },
              },
            ],
          }),
        ],
        booking: opts.dryRun ? null : { ...NO_BOOKING, replaced: 1 },
      }),
    );
    render(RuleApplyOffer, { rule: RULE, onClose });
    expect(await screen.findByText(/Apply to 1 imported transaction\?/)).toBeTruthy();
    expect(
      screen.getByText(/Food › Groceries → Codehost · Business › Software · #business/),
    ).toBeTruthy();
    expect(screen.getByText('1 entry moves in studio')).toBeTruthy();
    expect(screen.getByText('Expenses:Software')).toBeTruthy();
    expect(applyTransactionRule).toHaveBeenCalledWith(31, {
      dryRun: true,
      includeUser: false,
      limit: 50,
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Apply to 1' }));
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(true));
    expect(applyTransactionRule).toHaveBeenLastCalledWith(31, {
      dryRun: false,
      includeUser: false,
      token: 'tok-9',
    });
    expect(notifySuccess).toHaveBeenCalledWith(
      'Applied the rule to 1 imported transaction',
      expect.anything(),
    );
  });

  it("lists a split's postings for each ledger that moves", async () => {
    vi.mocked(applyTransactionRule).mockImplementation(async (_id, opts) =>
      ruleApplyResult({
        dry_run: opts.dryRun,
        changed: 1,
        summary: { ...ruleApplyResult().summary, split_changed: 1, booking_moved: { business: 1 } },
        changes: [
          change(4, {
            amount: '-80.00',
            kinds: ['split_changed'],
            after: { category_id: 1, category_label: 'Food › Groceries', tags: [], payee: null },
            bookings: [
              {
                ledger: 'business',
                before: null,
                after: {
                  posting: 'Expenses:Phone',
                  contra: 'Equity:Owner-Contributions',
                  postings: [{ account: 'Expenses:Phone', amount: '40.00' }],
                  amount: '40.00',
                },
              },
            ],
          }),
        ],
      }),
    );
    render(RuleApplyOffer, {
      rule: {
        ...RULE,
        actions: [
          { type: 'split', parts: [{ percent: '50', tags: ['business'] }, { rest: true }] },
        ],
      },
      onClose,
    });
    expect(await screen.findByText('1 split changes')).toBeTruthy();
    expect(screen.getByText('1 entry moves in business')).toBeTruthy();
    expect(screen.getByText('Expenses:Phone 40.00')).toBeTruthy();
  });

  it('says a split that does not fit waits, and moves no entry', async () => {
    vi.mocked(applyTransactionRule).mockImplementation(async (_id, opts) =>
      ruleApplyResult({
        dry_run: opts.dryRun,
        changed: 1,
        summary: { ...ruleApplyResult().summary, split_changed: 1, split_unfit: 1 },
        changes: [change(4, { kinds: ['split_changed', 'split_unfit'], bookings: [] })],
      }),
    );
    render(RuleApplyOffer, { rule: RULE, onClose });
    expect(
      await screen.findByText('1 split does not fit, so its transaction waits in Review'),
    ).toBeTruthy();
    expect(screen.queryByText(/entr(y|ies) moves? in/)).toBeNull();
  });

  it('shows the rest of the changes a page at a time', async () => {
    vi.mocked(applyTransactionRule).mockImplementation(async (_id, opts) =>
      ruleApplyResult({
        changed: 2,
        offset: opts.offset ?? 0,
        changes: opts.offset ? [change(5)] : [change(4)],
      }),
    );
    render(RuleApplyOffer, { rule: RULE, onClose });
    await screen.findByText('CODEHOST INC 4');
    expect(screen.queryByText('CODEHOST INC 5')).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Show 1 more of 1' }));
    expect(await screen.findByText('CODEHOST INC 5')).toBeTruthy();
    expect(applyTransactionRule).toHaveBeenLastCalledWith(31, {
      dryRun: true,
      includeUser: false,
      limit: 50,
      offset: 1,
    });
  });

  it('asks again with the rows the user classified when the box is ticked', async () => {
    vi.mocked(applyTransactionRule).mockImplementation(async (_id, opts) =>
      opts.includeUser
        ? ruleApplyResult({
            include_user: true,
            changed: 2,
            summary: { ...ruleApplyResult().summary, user_rows: 1 },
            changes: [change(4), change(6, { user: true })],
          })
        : ruleApplyResult({
            changed: 1,
            summary: { ...ruleApplyResult().summary, user_rows_left: 1 },
            changes: [change(4)],
          }),
    );
    render(RuleApplyOffer, { rule: RULE, onClose });
    await fireEvent.click(
      await screen.findByLabelText('Also add its tags to 1 transaction you classified'),
    );
    expect(await screen.findByText('yours')).toBeTruthy();
    expect(applyTransactionRule).toHaveBeenLastCalledWith(31, {
      dryRun: true,
      includeUser: true,
      limit: 50,
    });
  });

  it('reads the list again when the rows moved since it was made', async () => {
    vi.mocked(applyTransactionRule).mockImplementation(async (_id, opts) => {
      if (!opts.dryRun) throw new ApiError(409, { status: 'error', error: 'stale', stale: true });
      return ruleApplyResult({ changed: 1, changes: [change(4)] });
    });
    render(RuleApplyOffer, { rule: RULE, onClose });
    await fireEvent.click(await screen.findByRole('button', { name: 'Apply to 1' }));
    expect(await screen.findByText(/changed since this list was made/)).toBeTruthy();
    expect(onClose).not.toHaveBeenCalled();
    expect(applyTransactionRule).toHaveBeenCalledTimes(3);
  });

  it('reads the list again when a later page was made from moved rows', async () => {
    vi.mocked(applyTransactionRule).mockImplementation(async (_id, opts) =>
      opts.offset
        ? ruleApplyResult({ changed: 2, offset: 1, token: 'tok-moved', changes: [change(5)] })
        : ruleApplyResult({ changed: 2, changes: [change(4)] }),
    );
    render(RuleApplyOffer, { rule: RULE, onClose });
    await fireEvent.click(await screen.findByRole('button', { name: 'Show 1 more of 1' }));
    await waitFor(() => expect(applyTransactionRule).toHaveBeenCalledTimes(3));
    const more = await screen.findByRole('button', { name: 'Show 1 more of 1' });
    expect(more.getAttribute('aria-busy')).not.toBe('true');
    expect((more as HTMLButtonElement).disabled).toBe(false);
  });

  it('says another import is running rather than that the rows moved', async () => {
    vi.mocked(applyTransactionRule).mockImplementation(async (_id, opts) => {
      if (!opts.dryRun) {
        throw new ApiError(409, {
          status: 'error',
          error: 'another import is running',
          busy: true,
        });
      }
      return ruleApplyResult({ changed: 1, changes: [change(4)] });
    });
    render(RuleApplyOffer, { rule: RULE, onClose });
    await fireEvent.click(await screen.findByRole('button', { name: 'Apply to 1' }));
    expect(await screen.findByText('another import is running')).toBeTruthy();
    expect(screen.queryByText(/changed since this list was made/)).toBeNull();
  });

  it('closes when the only rows it matches are yours and it adds no tags', async () => {
    vi.mocked(applyTransactionRule).mockResolvedValue(
      ruleApplyResult({ summary: { ...ruleApplyResult().summary, user_rows_left: 2 } }),
    );
    render(RuleApplyOffer, {
      rule: { ...RULE, actions: [{ type: 'rename', payee: 'Codehost' }] } as TransactionRule,
      onClose,
    });
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(false));
  });

  it('shows nothing when the rule would change no imported row', async () => {
    vi.mocked(applyTransactionRule).mockResolvedValue(ruleApplyResult());
    render(RuleApplyOffer, { rule: RULE, onClose });
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(false));
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('closes unapplied on Not now', async () => {
    vi.mocked(applyTransactionRule).mockResolvedValue(
      ruleApplyResult({ in_scope: 2, changed: 1, changes: [change(4)] }),
    );
    render(RuleApplyOffer, { rule: RULE, onClose });
    await fireEvent.click(await screen.findByRole('button', { name: 'Not now' }));
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(false));
    expect(applyTransactionRule).toHaveBeenCalledTimes(1);
  });
});
