import { describe, expect, it } from 'vitest';
import { accountPattern, parseAccountPattern, patternMatches } from './taxPatterns';

describe('picked SE account patterns', () => {
  it('writes what core/tax.py se_account_pattern writes', () => {
    // The server's own output for these accounts (re.escape escapes the hyphen and dot).
    expect(accountPattern('Income:Interest-Income', false)).toBe('(?-i:Income:Interest\\-Income)$');
    expect(accountPattern('Expenses:Meals-50.Percent', true)).toBe(
      '(?-i:Expenses:Meals\\-50\\.Percent)(?::|$)',
    );
  });

  it('reads back what it wrote, and nothing hand-written', () => {
    for (const subtree of [false, true]) {
      const pattern = accountPattern('Income:Consulting-Fees', subtree);
      expect(parseAccountPattern(pattern)).toEqual({ account: 'Income:Consulting-Fees', subtree });
    }
    expect(parseAccountPattern('Income')).toBeNull();
    expect(parseAccountPattern('Income:Consulting|Interest')).toBeNull();
  });

  it('matches as the ledger query does', () => {
    const exact = accountPattern('Income:Consulting', false);
    const subtree = accountPattern('Income:Consulting', true);
    expect(patternMatches(exact, 'Income:Consulting')).toBe(true);
    expect(patternMatches(exact, 'Income:Consulting:Retainer')).toBe(false);
    expect(patternMatches(subtree, 'Income:Consulting:Retainer')).toBe(true);
    expect(patternMatches(subtree, 'Income:ConsultingX')).toBe(false);
    expect(patternMatches('income', 'Income:Interest-Income')).toBe(true);
    expect(patternMatches('(', 'Income:Interest')).toBe(false);
  });
});
