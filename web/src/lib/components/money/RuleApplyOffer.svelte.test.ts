import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import RuleApplyOffer from './RuleApplyOffer.svelte';
import { applyTransactionRule, type TransactionRule } from '$lib/money/api';
import { notifySuccess } from '@minot/ui/stores/notices';
import { NO_BOOKING } from './reviewFixtures';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  applyTransactionRule: vi.fn(),
}));
vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifySuccess: vi.fn(),
  notifyWarning: vi.fn(),
}));

const RULE = { id: 31, name: '', source: 'fidelity-fullview-csv' } as TransactionRule;
const CHANGE = {
  id: 4,
  date: '2026-12-02',
  description: 'CODEHOST INC 4471',
  amount: '-21.00',
  before: { category_id: 1, category_label: 'Food › Groceries', tags: [], payee: null },
  after: {
    category_id: 12,
    category_label: 'Business › Software',
    tags: ['business'],
    payee: 'Codehost',
  },
};

const onClose = vi.fn();

beforeEach(() => vi.clearAllMocks());
afterEach(() => cleanup());

describe('RuleApplyOffer', () => {
  it('offers the dry run count, applies on confirm and closes as applied', async () => {
    vi.mocked(applyTransactionRule).mockImplementation(async (_id, opts) => ({
      status: 'ok',
      rule_id: 31,
      dry_run: opts.dryRun,
      in_scope: 9,
      changed: 3,
      changes: [CHANGE],
      booking: opts.dryRun ? null : { ...NO_BOOKING, replaced: 3 },
    }));
    render(RuleApplyOffer, { rule: RULE, onClose });
    expect(await screen.findByText(/Apply to 3 imported transactions\?/)).toBeTruthy();
    expect(
      screen.getByText(/Food › Groceries → Codehost · Business › Software · #business/),
    ).toBeTruthy();
    expect(applyTransactionRule).toHaveBeenCalledWith(31, { dryRun: true });
    await fireEvent.click(screen.getByRole('button', { name: 'Apply to 3' }));
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(true));
    expect(applyTransactionRule).toHaveBeenLastCalledWith(31, { dryRun: false });
    expect(notifySuccess).toHaveBeenCalledWith(
      'Applied the rule to 3 imported transactions',
      expect.anything(),
    );
  });

  it('shows nothing when the rule would change no imported row', async () => {
    vi.mocked(applyTransactionRule).mockResolvedValue({
      status: 'ok',
      rule_id: 31,
      dry_run: true,
      in_scope: 0,
      changed: 0,
      changes: [],
      booking: null,
    });
    render(RuleApplyOffer, { rule: RULE, onClose });
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(false));
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('closes unapplied on Not now', async () => {
    vi.mocked(applyTransactionRule).mockResolvedValue({
      status: 'ok',
      rule_id: 31,
      dry_run: true,
      in_scope: 2,
      changed: 2,
      changes: [CHANGE],
      booking: null,
    });
    render(RuleApplyOffer, { rule: RULE, onClose });
    await fireEvent.click(await screen.findByRole('button', { name: 'Not now' }));
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(false));
    expect(applyTransactionRule).toHaveBeenCalledTimes(1);
  });
});
