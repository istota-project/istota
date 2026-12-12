import {
  Plug,
  BookOpen,
  ArrowLeftRight,
  Shapes,
  Receipt,
  PieChart,
  Landmark,
} from '@lucide/svelte';
import type { LucideIcon } from '@lucide/svelte';

/**
 * The money settings sections, in sidebar order.
 *
 * Lives here rather than in the settings layout because the sidebar is rendered
 * by `routes/money/+layout.svelte` — that layout owns the module's `AppShell`,
 * and a `Sidebar` has to be a sibling of `.shell-main` to be a column beside it
 * rather than a block scrolling inside it. Keeping the list in one importable
 * module is what stops the layout and the routes disagreeing about it.
 *
 * `href` is the suffix after `/money/settings`; the index section is `''`.
 */
export interface MoneySettingsSection {
  href: string;
  label: string;
  icon: LucideIcon;
}

export const MONEY_SETTINGS_SECTIONS: MoneySettingsSection[] = [
  { href: '', label: 'Connections', icon: Plug },
  // Before Transactions: which ledgers exist and what each takes from an
  // import is decided before how a transaction is classified.
  { href: '/ledgers', label: 'Ledgers', icon: BookOpen },
  // Between Connections and Invoicing because it is about ingestion, which is
  // what Connections is about: the credentials arrive there, and what an
  // imported transaction becomes is decided here.
  { href: '/transactions', label: 'Transactions', icon: ArrowLeftRight },
  // What the rules on Transactions classify into, so it follows them.
  { href: '/categories', label: 'Categories', icon: Shapes },
  { href: '/invoicing', label: 'Invoicing', icon: Receipt },
  { href: '/portfolio', label: 'Portfolio', icon: PieChart },
  { href: '/taxes', label: 'Taxes', icon: Landmark },
];
