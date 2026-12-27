/**
 * Rates are stored as fractions and shown and typed as percentages. Nobody
 * types 0.0495 for Illinois, and a field that silently takes 4.95 as a 495%
 * rate is a worse failure than the conversion is a complication.
 */

/** A stored fraction as the percentage a field shows. Drops the float noise of `0.093 * 100`. */
export function percentText(fraction: number | null | undefined): string {
  if (fraction === null || fraction === undefined) return '';
  return String(Number((fraction * 100).toFixed(6)));
}

/** A typed percentage as the stored fraction. */
export function fractionOf(percent: number): number {
  return Number((percent / 100).toFixed(8));
}
