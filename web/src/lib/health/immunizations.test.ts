import { describe, expect, it } from 'vitest';
import type { CoverageEntry } from '$lib/api';
import { spanText } from './duration';
import { dueText, groupCoverage } from './immunizations';

const entry = (name: string, status: string, category = 'routine') =>
  ({ name, display_name: name, status, category }) as CoverageEntry;

it('says a span in the unit a person would', () => {
  expect(spanText(1)).toBe('1 day');
  expect(spanText(13)).toBe('13 days');
  expect(spanText(30)).toBe('4 weeks');
  expect(spanText(365)).toBe('12 months');
  expect(spanText(3650)).toBe('10 years');
});

it('says how far the next dose is, either way', () => {
  expect(dueText(null)).toBe('');
  expect(dueText(0)).toBe('today');
  expect(dueText(-28)).toBe('4 weeks overdue');
  expect(dueText(270)).toBe('in 9 months');
});

describe('groupCoverage', () => {
  it('keeps every vaccine in exactly one list, the most pressing first', () => {
    const groups = groupCoverage(
      [
        entry('Tdap', 'up_to_date'),
        entry('Influenza', 'overdue'),
        entry('Shingles', 'never_recorded'),
        entry('Rabies', 'never_recorded', 'risk_based'),
        entry('Typhoid', 'expired', 'risk_based'),
      ],
      [entry('House blend', 'recorded')],
    );
    const names = (list: CoverageEntry[]) => list.map((c) => c.name);
    expect(names(groups.onRecord)).toEqual(['Influenza', 'Tdap', 'House blend']);
    expect(names(groups.missing)).toEqual(['Shingles']);
    expect(names(groups.riskBased)).toEqual(['Typhoid', 'Rabies']);
  });
});
