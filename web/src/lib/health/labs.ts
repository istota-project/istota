/** A lab's reference range, with one bound where only one is known, and '' for none. */
export function formatRange(low: number | null, high: number | null): string {
  if (low == null && high == null) return '';
  if (low == null) return `≤ ${high}`;
  if (high == null) return `≥ ${low}`;
  return `${low}–${high}`;
}

/** A marker's stored name as text: `Cholesterol_Total` is "Cholesterol Total". */
export function markerText(name: string): string {
  return name.replace(/_/g, ' ');
}

const ABBREVIATIONS: Record<string, string> = {
  'Vitamin D': 'Vit D',
  'Vitamin B12': 'Vit B12',
  'Cholesterol HDL Ratio': 'Chol/HDL',
  'Iron Saturation': 'Iron Sat',
};

/** For the labs grid, whose marker column is narrow: MCHC, never its full name. */
export function shortMarkerText(name: string): string {
  const text = markerText(name);
  return ABBREVIATIONS[text] ?? text;
}
