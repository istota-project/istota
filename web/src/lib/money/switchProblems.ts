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

/** The ledgers a message names: the one taking everything, and the ones taking a tag. */
export interface SwitchLedgerNames {
  all: string;
  tagged: string;
}

/**
 * What to do about a failed switch precondition, keyed on its `precondition`
 * id. The server's message says what is wrong; this says why it matters and
 * where to fix it. An unknown id gets no help rather than a guess.
 */
export function switchProblemHelp(
  problem: SwitchProblem,
  base: string,
  names: SwitchLedgerNames,
): SwitchProblemHelp | null {
  const { all, tagged } = names;
  switch (problem.precondition) {
    case 'conversion':
      return {
        detail: `Your Monarch category rules each book straight to an account in ${tagged}. Converting turns each into a category with an account per ledger, so ${all} can book it too. You see the list first, and the conversion can be reverted.`,
        links: [{ href: `${base}/money/settings/ledgers/convert`, label: 'Convert categories' }],
      };
    case 'accounts':
      return {
        detail: `The ${all} ledger books every transaction, so it needs its own account for each Monarch account. Fill them in under step 2 and save.`,
        links: [],
      };
    case 'ledgerless_rules':
      return {
        detail: `A rule with no ledger acts in every ledger. Once ${all} takes everything, a skip or an account meant for ${tagged} would reach ${all} too. With one Monarch profile the switch scopes these rules for you; with more than one it cannot tell which, so pick each rule's ledger.`,
        links: (problem.rule_ids ?? []).map((id) => ({
          href: `${base}/money/settings/transactions?rule=${id}`,
          label: `Open rule ${id}`,
        })),
      };
    case 'household':
      return {
        detail:
          'Pick the ledger that should take every transaction under "Ledger that takes everything".',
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
