import { describe, expect, it } from 'vitest';
import type { Medication } from '$lib/api';
import {
  frequencyText,
  frequencyToken,
  genericName,
  medicationFields,
  regimenText,
  takenFor,
} from './medications';

const med = (fields: Partial<Medication>) =>
  ({ name: 'Lipitor', active: true, category: 'prescription', ...fields }) as Medication;

describe('frequency', () => {
  it('reads a stored token as words and stores a suggestion as its token', () => {
    expect(frequencyText({ frequency: 'twice_daily' })).toBe('Twice daily');
    expect(frequencyToken('Twice daily')).toBe('twice_daily');
  });

  it('keeps anything else as typed', () => {
    expect(frequencyToken(' Before breakfast, except Sundays ')).toBe(
      'Before breakfast, except Sundays',
    );
    expect(frequencyText({ frequency: 'before breakfast' })).toBe('Before breakfast');
  });
});

it('puts whatever is recorded of the regimen on one line', () => {
  expect(regimenText(med({ dose: '40', dose_unit: 'mg', frequency: 'daily', route: 'oral' }))).toBe(
    '40 mg · Daily · Oral',
  );
  expect(regimenText(med({ frequency: 'as_needed' }))).toBe('As needed');
  expect(regimenText(med({}))).toBe('');
});

describe('takenFor', () => {
  it('counts to today for one being taken, and to the end date for one stopped', () => {
    expect(takenFor(med({ start_date: '2026-01-01' }), '2026-05-01')).toBe('4 months');
    expect(
      takenFor(
        med({ active: false, start_date: '2025-03-01', end_date: '2025-03-10' }),
        '2026-05-01',
      ),
    ).toBe('9 days');
  });

  it('says nothing without both dates, or for a start still ahead', () => {
    expect(takenFor(med({}), '2026-05-01')).toBe('');
    expect(takenFor(med({ active: false, start_date: '2025-03-01' }), '2026-05-01')).toBe('');
    expect(takenFor(med({ start_date: '2026-06-01' }), '2026-05-01')).toBe('');
  });
});

it('drops a generic name that only repeats the name', () => {
  expect(genericName(med({ name: 'Ibuprofen', generic_name: 'ibuprofen ' }))).toBe('');
  expect(genericName(med({ generic_name: 'Atorvastatin' }))).toBe('Atorvastatin');
});

it('sends an emptied field as null and a frequency as its token', () => {
  expect(medicationFields({ dose: ' 40 ', reason: '', frequency: 'Daily', active: false })).toEqual(
    {
      dose: '40',
      reason: null,
      frequency: 'daily',
      active: false,
    },
  );
});
