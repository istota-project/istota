import type { SelectOption } from '@minot/ui';

/**
 * The ledger and source pickers of the Transactions section.
 *
 * The answer to "which ledgers and sources can a rule name" is not the
 * configured list alone. A ledger renamed in the money TOML leaves its rule
 * effects behind at the old name, and a picker built from the configuration
 * would make them unreachable. So every value rules already use is unioned
 * in, the same way `PortfolioClassificationsCard` unions the classes in use
 * with the canonical vocabulary.
 *
 * The two are not symmetrical, and follow the store. A ledger is user-typed
 * and matched case-insensitively (stored lowercased in a rule's actions), so
 * `Personal` and `personal` are one option. A source is an
 * `ImportSource.name`, code-owned and matched exactly.
 */

/**
 * The filter's "every source" entry. Distinct from `''`, which is a stored
 * value meaning any source and selects only the rules written that way.
 * Written as an escape rather than a word because a source name comes from
 * the importer registry and cannot contain a NUL.
 */
export const ALL_SCOPES = '\u0000all';

/**
 * The transaction sources that ship, in the order the picker offers them.
 * A source added later arrives in the union as soon as one rule names it.
 */
export const KNOWN_SOURCES = ['monarch-api', 'monarch-csv'];

interface ScopeOpts {
  /** Prepend the "every source" filter entry. Never on a write form. */
  all?: boolean;
  /**
   * A value that must be selectable whatever the union says: a write form
   * holding a stored value. `Select` renders its placeholder for a value no
   * option has, which would show a rule's stored scope as blank.
   */
  keep?: string;
}

function notSentinel(value: string): boolean {
  return value !== ALL_SCOPES;
}

/**
 * Configured ledgers, unioned with the ledgers rules name.
 *
 * The configured spelling wins a case-insensitive collision: it is the one
 * the user sees everywhere else in the module. `anyLabel` names the `''`
 * entry, "Any ledger" unless the caller says otherwise.
 */
export function ledgerScopeOptions(
  configured: string[],
  inUse: string[],
  opts: ScopeOpts & { anyLabel?: string } = {},
): SelectOption[] {
  const seen = new Map<string, string>();
  for (const name of [...configured, ...inUse]) {
    if (name && notSentinel(name) && !seen.has(name.toLowerCase())) {
      seen.set(name.toLowerCase(), name);
    }
  }
  const named = [...seen.values()].sort((a, b) => a.localeCompare(b));
  const kept = opts.keep && notSentinel(opts.keep) && !named.includes(opts.keep) ? [opts.keep] : [];
  return [
    { value: '', label: opts.anyLabel ?? 'Any ledger' },
    ...[...named, ...kept].map((value) => ({ value, label: value })),
  ];
}

/** The shipped transaction sources, unioned with every source a rule names. */
export function sourceScopeOptions(
  rules: { source: string }[],
  opts: ScopeOpts = {},
): SelectOption[] {
  const named = [...new Set([...KNOWN_SOURCES, ...rules.map((r) => r.source)])]
    .filter((value) => Boolean(value) && notSentinel(value))
    .sort((a, b) => a.localeCompare(b));
  const kept = opts.keep && notSentinel(opts.keep) && !named.includes(opts.keep) ? [opts.keep] : [];
  return [
    ...(opts.all ? [{ value: ALL_SCOPES, label: 'All sources' }] : []),
    { value: '', label: 'Any source' },
    ...[...named, ...kept].map((value) => ({ value, label: value })),
  ];
}
