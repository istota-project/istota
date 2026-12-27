import type { CoverageEntry, ImmunizationStatus } from '$lib/api';
import type { SelectOption } from '@minot/ui';
import { spanText } from './duration';

export const DOSE_ROUTE_OPTIONS: SelectOption[] = [
  { value: '', label: '' },
  { value: 'IM', label: 'IM' },
  { value: 'SC', label: 'SC' },
  { value: 'oral', label: 'Oral' },
  { value: 'nasal', label: 'Nasal' },
];

export const DOSE_FIELDS = [
  'name',
  'date_given',
  'product_name',
  'manufacturer',
  'dose_label',
  'lot_number',
  'route',
  'site',
  'administered_by',
  'facility',
  'cvx_code',
  'notes',
] as const;

/** How far the next dose is, either way: "5 years overdue", "in 9 months", "today". */
export function dueText(daysUntilDue: number | null): string {
  if (daysUntilDue === null) return '';
  if (daysUntilDue === 0) return 'today';
  if (daysUntilDue < 0) return `${spanText(-daysUntilDue)} overdue`;
  return `in ${spanText(daysUntilDue)}`;
}

const STATUS_ORDER: Record<ImmunizationStatus, number> = {
  overdue: 0,
  expired: 0,
  due_soon: 1,
  series_incomplete: 2,
  up_to_date: 3,
  recorded: 4,
  never_recorded: 5,
  risk_based: 6,
};

/** What needs doing first, then by name. */
function byStatus(a: CoverageEntry, b: CoverageEntry): number {
  return (
    (STATUS_ORDER[a.status] ?? 9) - (STATUS_ORDER[b.status] ?? 9) ||
    a.display_name.localeCompare(b.display_name)
  );
}

/** Coverage in the three lists the page shows: what is on record, what the
 *  schedule recommends and the record lacks, and what only some people need. */
export function groupCoverage(coverage: CoverageEntry[], other: CoverageEntry[]) {
  const scheduled = coverage.filter((c) => c.category !== 'risk_based');
  return {
    onRecord: [...scheduled.filter((c) => c.status !== 'never_recorded'), ...other].sort(byStatus),
    missing: scheduled.filter((c) => c.status === 'never_recorded').sort(byStatus),
    riskBased: coverage.filter((c) => c.category === 'risk_based').sort(byStatus),
  };
}
