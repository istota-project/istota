import { expect, it } from 'vitest';
import { formatRange, markerText, shortMarkerText } from './labs';

it('writes a range with one bound as a limit, and none as nothing', () => {
  expect(formatRange(4, 11)).toBe('4–11');
  expect(formatRange(null, 200)).toBe('≤ 200');
  expect(formatRange(60, null)).toBe('≥ 60');
  expect(formatRange(0, 5)).toBe('0–5');
  expect(formatRange(null, null)).toBe('');
});

it('reads a stored marker name as text', () => {
  expect(markerText('Cholesterol_Total')).toBe('Cholesterol Total');
  expect(shortMarkerText('Vitamin_B12')).toBe('Vit B12');
  expect(shortMarkerText('MCHC')).toBe('MCHC');
});
