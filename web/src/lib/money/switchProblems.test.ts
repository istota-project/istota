import { describe, expect, it } from 'vitest';
import { switchProblemHelp } from './switchProblems';

const NAMES = { all: 'home', tagged: 'atelier and press' };

describe('switchProblemHelp', () => {
  it('links the conversion and names the ledgers', () => {
    const help = switchProblemHelp(
      { precondition: 'conversion', message: 'convert the Monarch category rules first' },
      '/istota',
      NAMES,
    );
    expect(help?.links).toEqual([
      { href: '/istota/money/settings/ledgers/convert', label: 'Convert categories' },
    ]);
    expect(help?.detail).toContain('an account in atelier and press');
    expect(help?.detail).toContain('so home can book it too');
    expect(help?.detail).not.toMatch(/household|business/);
  });

  it('links each ledgerless rule to its own page', () => {
    const help = switchProblemHelp(
      { precondition: 'ledgerless_rules', message: '2 rules name no ledger', rule_ids: [1, 7] },
      '/istota',
      NAMES,
    );
    expect(help?.links).toEqual([
      { href: '/istota/money/settings/transactions?rule=1', label: 'Open rule 1' },
      { href: '/istota/money/settings/transactions?rule=7', label: 'Open rule 7' },
    ]);
    expect(help?.detail).toContain('Once home takes everything');
    expect(help?.detail).toContain('meant for atelier and press would reach home too');
  });

  it('names the ledger taking everything for the accounts check', () => {
    const help = switchProblemHelp(
      { precondition: 'accounts', message: 'map each Monarch account', accounts: ['X'] },
      '/istota',
      NAMES,
    );
    expect(help?.detail).toMatch(/^The home ledger books every transaction/);
    expect(help?.links).toEqual([]);
  });

  it('gives no help for a precondition it does not know', () => {
    expect(
      switchProblemHelp({ precondition: 'something_new', message: 'no' }, '/istota', NAMES),
    ).toBeNull();
  });
});
