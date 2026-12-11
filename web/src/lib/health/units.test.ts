import { describe, expect, it } from 'vitest';
import { labValueForSave } from './units';

describe('labValueForSave', () => {
  it('sends a number as a number', () => {
    expect(labValueForSave(92)).toBe(92);
    expect(labValueForSave('5.4')).toBe(5.4);
    expect(labValueForSave(0)).toBe(0);
  });

  it('sends a blank value as null, not 0', () => {
    expect(labValueForSave(null)).toBeNull();
    expect(labValueForSave(undefined)).toBeNull();
    expect(labValueForSave('')).toBeNull();
  });
});
