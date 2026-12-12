import type { ImportedTransaction, LedgerSettingsRow, UnmappedAccount } from './api';

/**
 * The ledger an unmapped account is asked about first: the one taking
 * everything, else the default, else the first unarchived one. Lowercase,
 * as import-account ledger keys are; '' with no ledger.
 */
export function householdLedger(ledgers: LedgerSettingsRow[]): string {
  const active = ledgers.filter((l) => l.archived_at === null);
  const found = active.find((l) => l.takes === 'all') ?? active.find((l) => l.default) ?? active[0];
  return found?.name.toLowerCase() ?? '';
}

/** The other unarchived ledgers, offered behind More on the mapping card. */
export function otherLedgerNames(ledgers: LedgerSettingsRow[], household: string): string[] {
  return ledgers
    .filter((l) => l.archived_at === null)
    .map((l) => l.name.toLowerCase())
    .filter((name) => name !== household);
}

/** The asset and liability accounts an import account's rows can book against. */
export function balanceSheetAccounts(accounts: { account: string }[]): string[] {
  return accounts
    .map((a) => a.account)
    .filter((a) => a.startsWith('Assets:') || a.startsWith('Liabilities:'));
}

export interface UnmappedSourceAccount extends UnmappedAccount {
  source: string;
  /** The source's own name for the account, where `source_account` is an id. */
  name: string;
}

/**
 * The accounts stored rows wait on, one per source account, with the row
 * count and date range the mapping card shows: what Review offers to map
 * for rows flagged `unmapped_account`.
 */
export function unmappedSourceAccounts(rows: ImportedTransaction[]): UnmappedSourceAccount[] {
  const byKey = new Map<string, UnmappedSourceAccount>();
  for (const row of rows) {
    if (!row.review_flags.includes('unmapped_account')) continue;
    const key = `${row.source}\u0000${row.source_account}`;
    const found = byKey.get(key);
    if (!found) {
      byKey.set(key, {
        source: row.source,
        source_account: row.source_account,
        name: row.source_account_name,
        rows: 1,
        first_date: row.date,
        last_date: row.date,
      });
      continue;
    }
    found.rows += 1;
    if (row.date < found.first_date) found.first_date = row.date;
    if (row.date > found.last_date) found.last_date = row.date;
    found.name ||= row.source_account_name;
  }
  return [...byKey.values()];
}
