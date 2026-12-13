import type { SwitchProblem } from './api';

export interface SwitchProblemLink {
  href: string;
  label: string;
}

export interface SwitchProblemHelp {
  /** What the check is for and what fixes it. */
  detail: string;
  links: SwitchProblemLink[];
}

/** The id of the accounts list on the switch page, for the accounts problem's link. */
export const SWITCH_ACCOUNTS_ANCHOR = 'monarch-accounts';

/**
 * What to do about a failed switch precondition, keyed on its `precondition`
 * id. The server's message says what is wrong; this says why it matters and
 * where to fix it. An unknown id gets no help rather than a guess.
 */
export function switchProblemHelp(problem: SwitchProblem, base: string): SwitchProblemHelp | null {
  switch (problem.precondition) {
    case 'conversion':
      return {
        detail:
          'Your Monarch category rules each book straight to an account in one ledger. Converting turns each into a category with an account per ledger, so household can book it too. You see a preview first, and the conversion can be reverted.',
        links: [{ href: `${base}/money/settings/ledgers/convert`, label: 'Convert categories' }],
      };
    case 'accounts':
      return {
        detail:
          'Household books every transaction, so it needs to know which of its accounts each Monarch account is. Press Map on each account marked Not mapped and fill in its household account, then run the dry run again.',
        links: [{ href: `#${SWITCH_ACCOUNTS_ANCHOR}`, label: 'Go to the Monarch accounts' }],
      };
    case 'ledgerless_rules':
      return {
        detail:
          'A rule with no ledger acts in every ledger. Once household takes everything, a skip or a business account in such a rule would reach household too. With one Monarch profile the switch scopes these rules to its ledger for you; with more than one it cannot tell which, so open each rule and pick its ledger.',
        links: (problem.rule_ids ?? []).map((id) => ({
          href: `${base}/money/settings/transactions?rule=${id}`,
          label: `Open rule ${id}`,
        })),
      };
    case 'household':
      return {
        detail:
          'Pick the ledger that should take every transaction under Household ledger above, then run the dry run again.',
        links: [],
      };
    case 'profiles':
      return {
        detail:
          'Each Monarch profile must book into its own ledger, and that ledger must be in use. Change the profile in the Monarch card on the Ledgers page.',
        links: [{ href: `${base}/money/settings/ledgers`, label: 'Open Ledgers' }],
      };
    default:
      return null;
  }
}
