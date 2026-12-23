import { describe, expect, it } from 'vitest';
import { splitUncounted } from './uncountedAccounts';

const row = (account: string, amount = 1) => ({ account, amount });

describe('splitUncounted', () => {
  it('names all of a short list, income first', () => {
    const accounts = [row('Expenses:A'), row('Expenses:B'), row('Expenses:C'), row('Income:X')];
    expect(splitUncounted([...accounts, row('Income:Y', 9)])).toEqual({
      named: ['Income:Y', 'Income:X', 'Expenses:A', 'Expenses:B', 'Expenses:C'],
      rest: [],
      income: 2,
    });
  });

  it('names only income accounts once some are left out', () => {
    const expenses = ['A', 'B', 'C', 'D', 'E'].map((n) => row(`Expenses:${n}`));
    expect(splitUncounted([...expenses, row('Income:X')])).toEqual({
      named: ['Income:X'],
      rest: expenses.map((a) => a.account),
      income: 1,
    });
  });

  it('names the first few of a long list with no income account', () => {
    const expenses = ['A', 'B', 'C', 'D', 'E', 'F'].map((n) => row(`Expenses:${n}`));
    const split = splitUncounted(expenses);
    expect(split.named).toEqual(['Expenses:A', 'Expenses:B', 'Expenses:C']);
    expect(split.rest).toHaveLength(3);
    expect(split.income).toBe(0);
  });
});
