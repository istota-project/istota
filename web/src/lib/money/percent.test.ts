import { describe, expect, it } from 'vitest';
import { fractionOf, percentText } from './percent';

describe('rates as percentages', () => {
  it('shows a stored fraction without float noise', () => {
    expect(percentText(0.093)).toBe('9.3');
    expect(percentText(0.9235)).toBe('92.35');
    expect(percentText(0)).toBe('0');
    expect(percentText(null)).toBe('');
  });

  it('gives back the fraction that was shown', () => {
    for (const rate of [0.124, 0.029, 0.9235, 0.0495, 0.133, 0.10275, 0]) {
      expect(fractionOf(Number(percentText(rate)))).toBe(rate);
    }
  });
});
