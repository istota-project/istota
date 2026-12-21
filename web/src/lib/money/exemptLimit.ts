import type { EntityRow, ExemptLimitStatus, GeneratedInvoice } from './api';
import { formatDecimal } from '$lib/format';

export interface ExemptLimitWarning {
  key: string;
  variant: 'warn' | 'danger';
  title: string;
  body: string;
}

function pln(value: string): string {
  return `${formatDecimal(Number(value))} PLN`;
}

/** One sentence on how much of the year's limit a status has used. */
export function exemptLimitSummary(status: ExemptLimitStatus): string {
  const limit = status.prorated
    ? `${pln(status.limit)} (pro rata for the first year)`
    : pln(status.limit);
  return `Exempt sales in ${status.year}: ${pln(status.total)} of ${limit}, ${status.percent}%.`;
}

/** The warning a status calls for at 80% or past the limit, else null. */
export function exemptLimitWarning(
  status: ExemptLimitStatus,
  entityName: string,
): ExemptLimitWarning | null {
  if (status.level === 'ok') return null;
  const over = status.level === 'over';
  const tail = over
    ? ' Issuing past the limit is refused: the exemption ends at that transaction, so switch the entity to registered for VAT first.'
    : ' An invoice that would cross the limit is refused.';
  const unpriced = status.unpriced
    ? ' An invoice in a currency with no stored NBP rate is not counted yet.'
    : '';
  return {
    key: `${status.entity}:${status.year}`,
    variant: over ? 'danger' : 'warn',
    title: over
      ? `${entityName}: past the ${status.year} VAT exemption limit`
      : `${entityName}: ${status.percent}% of the ${status.year} VAT exemption limit`,
    body: exemptLimitSummary(status) + tail + unpriced,
  };
}

/**
 * The warnings a generate preview carries, one per entity and year: the
 * last invoice's status, since a preview's statuses are a running total.
 */
export function exemptLimitWarnings(
  invoices: GeneratedInvoice[],
  entities: EntityRow[],
): ExemptLimitWarning[] {
  const latest = new Map<string, ExemptLimitStatus>();
  for (const invoice of invoices) {
    const status = invoice.exempt_limit;
    if (status) latest.set(`${status.entity}:${status.year}`, status);
  }
  const names = new Map(entities.map((e) => [e.key, e.name || e.key]));
  const warnings: ExemptLimitWarning[] = [];
  for (const status of latest.values()) {
    const warning = exemptLimitWarning(status, names.get(status.entity) ?? status.entity);
    if (warning) warnings.push(warning);
  }
  return warnings;
}
