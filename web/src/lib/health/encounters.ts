import type { Encounter } from '$lib/api';
import type { SelectOption } from '@minot/ui';

const LABELS: Record<string, string> = {
  visit: 'Visit',
  procedure: 'Procedure',
  screening: 'Screening',
  hospitalization: 'Hospital',
  er: 'ER',
  telehealth: 'Telehealth',
  imaging: 'Imaging',
  dental: 'Dental',
  other: 'Other',
};

// Suggestions: the server accepts any text as an encounter type.
export const ENCOUNTER_TYPES = Object.keys(LABELS);

/** A stored token or free text as a label: `primary_care` reads "Primary care". */
export function humanize(text: string | null | undefined): string {
  const words = (text ?? '').replaceAll('_', ' ').trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function encounterTypeLabel(type: string | null | undefined): string {
  return (type && LABELS[type]) || humanize(type) || 'Unknown';
}

/**
 * The type choices, with any type already in use added, so a select never
 * silently switches a free-text type to its first option.
 */
export function encounterTypeOptions(inUse: (string | null | undefined)[] = []): SelectOption[] {
  const types = new Set([...ENCOUNTER_TYPES, ...inUse.filter((t) => !!t)] as string[]);
  return [...types].map((t) => ({ value: t, label: encounterTypeLabel(t) }));
}

export function encounterWho(e: Pick<Encounter, 'provider' | 'facility'>): string {
  return [e.provider, e.facility].filter(Boolean).join(' · ');
}

export const ENCOUNTER_FIELDS = [
  'encounter_date',
  'encounter_type',
  'provider',
  'facility',
  'specialty',
  'reason',
  'notes',
] as const;

/** What a visit was for, else the specialty, else its kind. */
export function encounterTitle(e: Encounter): string {
  return e.reason || humanize(e.specialty) || encounterTypeLabel(e.encounter_type);
}
