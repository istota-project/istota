import { expect, it } from 'vitest';
import type { Encounter } from '$lib/api';
import { encounterTitle, encounterTypeOptions } from './encounters';

const encounter = (fields: Partial<Encounter>) =>
  ({ encounter_type: 'visit', reason: null, specialty: null, ...fields }) as Encounter;

it('names an encounter by its reason, else its specialty, else its type', () => {
  expect(encounterTitle(encounter({ reason: 'Annual physical', specialty: 'primary_care' }))).toBe(
    'Annual physical',
  );
  expect(encounterTitle(encounter({ specialty: 'primary_care' }))).toBe('Primary care');
  expect(encounterTitle(encounter({}))).toBe('Visit');
});

it('offers a free-text type already in use, so a select cannot change it', () => {
  const options = encounterTypeOptions(['house_call', 'visit', null]);
  expect(options.filter((o) => o.value === 'visit')).toHaveLength(1);
  expect(options).toContainEqual({ value: 'house_call', label: 'House call' });
});
