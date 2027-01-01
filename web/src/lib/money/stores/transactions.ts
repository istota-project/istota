import { writable } from 'svelte/store';
import { getContext, setContext } from 'svelte';
import { base } from '$app/paths';

/** Full account name selected in the sidebar, or empty string for all. */
export const selectedAccount = writable('');

/** The transactions list's year, or 0 for all years. */
export const selectedYear = writable(0);

/** The reports' year, or 0 for all years. Its own store: the list opens on all
 *  years, and a statement opens on the current one. */
export const selectedReportYear = writable(new Date().getFullYear());

/** Free-text filter for payee/narration, or #tag for tag filter. */
export const filterText = writable('');

/** `ledger` is '' when the address names none, which keeps the ledger already picked. */
export type TransactionSelection = { account: string; year: number; ledger: string };

export function encodeTransactionSelection(
  selection: TransactionSelection,
): Record<string, string> {
  const params: Record<string, string> = {};
  if (selection.ledger) params.ledger = selection.ledger;
  if (selection.account) params.account = selection.account;
  params.year = selection.year ? String(selection.year) : 'all';
  return params;
}

export function transactionsUrl(account: string, year: number): string {
  const query = new URLSearchParams(encodeTransactionSelection({ account, year, ledger: '' }));
  return `${base}/money/transactions/?${query}`;
}

const TRANSACTION_ACCOUNTS = Symbol('transaction-accounts');

/** The selected ledger's account names, loaded once by the transactions layout. */
export function setTransactionAccounts(names: () => string[]): void {
  setContext(TRANSACTION_ACCOUNTS, names);
}

export function getTransactionAccounts(): () => string[] {
  const names = getContext<(() => string[]) | undefined>(TRANSACTION_ACCOUNTS);
  if (!names) throw new Error('getTransactionAccounts() outside the transactions layout');
  return names;
}

const TRANSACTION_NAVIGATION = Symbol('transaction-navigation');
type TransactionNavigation = (account: string) => void;

export function setTransactionNavigation(navigate: TransactionNavigation): void {
  setContext(TRANSACTION_NAVIGATION, navigate);
}

export function getTransactionNavigation(): TransactionNavigation {
  const navigate = getContext<TransactionNavigation | undefined>(TRANSACTION_NAVIGATION);
  if (!navigate) throw new Error('getTransactionNavigation() outside the transactions layout');
  return navigate;
}
