import { describe, expect, it } from 'vitest';
import {
  displayBalance,
  singleAmount,
  sumConverted,
  unconvertedLines,
  withFigures,
} from './accounts';

const row = (account: string, position: string) => ({ account, 'sum(position)': position });

describe('displayBalance', () => {
  it('turns every amount of a credit account round, and no cost', () => {
    expect(displayBalance('-10205.25 USD', 'Income:Pay')).toBe('10205.25 USD');
    expect(displayBalance('-97.00 EUR, 12.00 USD', 'Income:Pay')).toBe('97.00 EUR, -12.00 USD');
    expect(displayBalance('-3 VTI {100.00 USD}, -1,200.00 USD', 'Income:Shares')).toBe(
      '3 VTI {100.00 USD}, 1,200.00 USD',
    );
  });

  it('leaves a debit account as the ledger has it', () => {
    expect(displayBalance('97.00 EUR, -12.00 USD', 'Expenses:Travel')).toBe(
      '97.00 EUR, -12.00 USD',
    );
  });
});

describe('singleAmount', () => {
  it('reads one plain amount and refuses the rest', () => {
    expect(singleAmount('40.98 USD')).toEqual({ value: 40.98, currency: 'USD' });
    expect(singleAmount('  -1,350.00 EUR ')).toEqual({ value: -1350, currency: 'EUR' });
    expect(singleAmount('97.00 EUR, 12.00 USD')).toBeNull();
    expect(singleAmount('3 VTI {100.00 USD}')).toBeNull();
    expect(singleAmount('')).toBeNull();
  });
});

describe('withFigures', () => {
  it("keeps the server's figures", () => {
    const rows = [{ ...row('Expenses:Travel', '97.00 EUR'), converted: '106.70', unconverted: [] }];
    expect(withFigures(rows, 'USD')).toEqual({ rows, currency: 'USD', fromServer: true });
  });

  it('counts the amounts of a single-currency ledger as they are', () => {
    const figures = withFigures(
      [row('Expenses:Food', '40.00 USD'), row('Expenses:Rent', '')],
      'USD',
    );
    expect(figures.fromServer).toBe(false);
    expect(sumConverted(figures.rows)).toBe(40);
    expect(unconvertedLines(figures.rows)).toEqual([]);
  });

  it('never adds two currencies in a ledger that sets no operating one', () => {
    const figures = withFigures(
      [
        row('Assets:Broker', '3 VTI {100.00 USD}'),
        row('Assets:Wise', '50.00 EUR'),
        row('Assets:Bank', '10.00 USD'),
        row('Assets:Empty', ''),
        row('Assets:Till', '0.00 USD'),
        row('Assets:Cash', '7.00 EUR, 5.00 USD'),
      ],
      null,
    );
    expect(figures.currency).toBe('USD');
    expect(sumConverted(figures.rows)).toBe(15);
    expect(unconvertedLines(figures.rows)).toEqual([
      'Assets:Broker: 3 VTI {100.00 USD}',
      'Assets:Wise: 50.00 EUR',
      'Assets:Cash: 7.00 EUR',
    ]);
  });
});
