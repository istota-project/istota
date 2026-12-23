import type { TaxAccountTotal } from './api';

/** Up to this many are named in full; past it a few are, and the rest are behind a disclosure. */
const NAME_ALL = 5;
const NAME_FIRST = 3;

export interface UncountedAccounts {
  /** Named in the notice itself. */
  named: string[];
  /** Behind the disclosure, income accounts first. */
  rest: string[];
  /** How many of them all are income accounts. */
  income: number;
}

/**
 * Which uncounted accounts the tax page names. Income accounts come first,
 * the largest dollar total first, since one missed makes the estimate too low.
 * The total leaves out currencies with no rate. When any
 * must be left out, the ones named are all of the leading kind.
 */
export function splitUncounted(accounts: TaxAccountTotal[]): UncountedAccounts {
  const income = accounts
    .filter((a) => a.account.startsWith('Income:'))
    .sort((a, b) => Math.abs(b.amount) - Math.abs(a.amount));
  const others = accounts.filter((a) => !a.account.startsWith('Income:'));
  const names = [...income, ...others].map((a) => a.account);
  const shown =
    names.length <= NAME_ALL ? names.length : Math.min(NAME_FIRST, income.length || NAME_FIRST);
  return { named: names.slice(0, shown), rest: names.slice(shown), income: income.length };
}
