import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import type { SplitPart } from '$lib/money/api';
import Harness from './SplitPartsEditor.harness.svelte';

afterEach(cleanup);

const HALF: SplitPart[] = [{ percent: '50', tags: ['business'] }, { rest: true }];

const sent = () => JSON.parse(screen.getByTestId('sent').textContent ?? '[]');
const part = (name: string) => screen.getByRole('group', { name });

describe('SplitPartsEditor', () => {
  it('shows what the rest takes of the transaction, following the shares', async () => {
    render(Harness, { initial: HALF, amount: '-80.00' });
    expect(within(part('The rest')).getByText('40.00')).toBeTruthy();
    await fireEvent.input(within(part('Part 1')).getByLabelText('Part 1 share'), {
      target: { value: '25' },
    });
    expect(within(part('The rest')).getByText('60.00')).toBeTruthy();
    expect(sent()).toEqual([{ percent: '25', tags: ['business'] }, { rest: true }]);
  });

  it('switches a share between a percent and a fixed amount', async () => {
    render(Harness, { initial: HALF, amount: '-80.00' });
    await fireEvent.click(within(part('Part 1')).getByRole('radio', { name: 'Amount' }));
    expect(sent()[0]).toEqual({ amount: '50', tags: ['business'] });
    // 50.00 of 80.00 fixed leaves 30.00.
    expect(within(part('The rest')).getByText('30.00')).toBeTruthy();
  });

  it('says when the fixed shares take more than the transaction', async () => {
    render(Harness, {
      initial: [{ amount: '90.00', category_id: 1 }, { rest: true }],
      amount: '-80.00',
    });
    expect(
      within(part('The rest')).getByText('The shares take 10.00 more than the transaction'),
    ).toBeTruthy();
  });

  it('adds a part before the rest and removes it again, never below two', async () => {
    render(Harness, { initial: HALF, amount: '-80.00' });
    expect(screen.getByRole('button', { name: 'Remove part 1' })).toHaveProperty('disabled', true);
    await fireEvent.click(screen.getByRole('button', { name: 'Add part' }));
    expect(sent()).toEqual([
      { percent: '50', tags: ['business'] },
      { percent: '' },
      { rest: true },
    ]);
    await fireEvent.click(screen.getByRole('button', { name: 'Remove part 1' }));
    expect(sent()).toEqual([{ percent: '' }, { rest: true }]);
  });

  it('shows each refusal beside the part its path names', () => {
    render(Harness, {
      initial: [{ amount: '90.00', category_id: 1 }, { rest: true }],
      amount: '-80.00',
      errors: {
        'splits[0].amount': 'the fixed amounts add up to more than the transaction',
        'splits[1]': 'only one part may leave category, tags and ledgers unset',
      },
    });
    const share = within(part('Part 1')).getByLabelText('Part 1 share');
    expect(share.getAttribute('aria-invalid')).toBe('true');
    expect(
      within(part('Part 1')).getByText('the fixed amounts add up to more than the transaction'),
    ).toBeTruthy();
    expect(
      within(part('The rest')).getByText(
        'only one part may leave category, tags and ledgers unset',
      ),
    ).toBeTruthy();
  });

  it('reads "What is left" for a rule, which has no amount', () => {
    render(Harness, { initial: HALF });
    expect(within(part('The rest')).getByText('What is left')).toBeTruthy();
  });

  it('offers "Same as transaction" for a part that keeps the row\'s category', () => {
    render(Harness, { initial: HALF, amount: '-80.00' });
    const category = within(part('Part 1')).getByRole('combobox', {
      name: 'Part 1 category',
    }) as HTMLInputElement;
    expect(category.value).toBe('Same as transaction');
  });
});
