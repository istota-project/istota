import type { Medication, MedicationCategory, MedicationFields } from '$lib/api';
import type { SelectOption } from '@minot/ui';
import { localDateISO } from '@minot/ui/dateFormat';
import { textFields } from './recordForm';
import { daysBetween, spanText } from './duration';

export const CATEGORY_OPTIONS: SelectOption[] = [
  { value: 'prescription', label: 'Prescription' },
  { value: 'otc', label: 'OTC' },
  { value: 'supplement', label: 'Supplement' },
];

export function categoryLabel(category: string): string {
  return CATEGORY_OPTIONS.find((o) => o.value === category)?.label ?? category;
}

// The skill's vocabulary, stored as the token. Suggestions only: anything else
// is stored as typed.
const FREQUENCIES: Record<string, string> = {
  daily: 'Daily',
  twice_daily: 'Twice daily',
  three_times_daily: 'Three times daily',
  every_other_day: 'Every other day',
  weekly: 'Weekly',
  monthly: 'Monthly',
  as_needed: 'As needed',
};
export const FREQUENCY_SUGGESTIONS = Object.values(FREQUENCIES);

export const ROUTE_OPTIONS: SelectOption[] = [
  { value: '', label: '—' },
  { value: 'oral', label: 'Oral' },
  { value: 'topical', label: 'Topical' },
  { value: 'injection', label: 'Injection' },
  { value: 'inhalation', label: 'Inhalation' },
  { value: 'sublingual', label: 'Sublingual' },
  { value: 'transdermal', label: 'Transdermal' },
  { value: 'nasal', label: 'Nasal' },
  { value: 'ophthalmic', label: 'Ophthalmic' },
  { value: 'other', label: 'Other' },
];

const sentence = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);

export function frequencyText(m: Pick<Medication, 'frequency'>): string {
  const stored = m.frequency ?? '';
  return FREQUENCIES[stored] ?? sentence(stored.replaceAll('_', ' '));
}

/** What the frequency field holds, as it is stored: a suggestion goes back to its token. */
export function frequencyToken(text: string): string {
  const typed = text.trim();
  const asToken = typed.toLowerCase().replace(/\s+/g, '_');
  return asToken in FREQUENCIES ? asToken : typed;
}

export function doseText(m: Pick<Medication, 'dose' | 'dose_unit'>): string {
  if (!m.dose) return '';
  return m.dose_unit ? `${m.dose} ${m.dose_unit}` : m.dose;
}

export function routeText(m: Pick<Medication, 'route'>): string {
  return ROUTE_OPTIONS.find((o) => o.value && o.value === m.route)?.label ?? m.route ?? '';
}

/** Dose, frequency and route on one line, whichever of them are recorded. */
export function regimenText(m: Medication): string {
  return [doseText(m), frequencyText(m), routeText(m)].filter(Boolean).join(' · ');
}

/** How long it has been taken, or was; '' without the dates to say it. */
export function takenFor(m: Medication, today = localDateISO()): string {
  const end = m.active ? today : m.end_date;
  if (!m.start_date || !end) return '';
  const days = daysBetween(m.start_date, end);
  return days === null || days < 1 ? '' : spanText(days);
}

/** The generic name, when it says something the name does not. */
export function genericName(m: Medication): string {
  const generic = m.generic_name?.trim() ?? '';
  return generic.toLowerCase() === m.name.trim().toLowerCase() ? '' : generic;
}

/** A medication as a form holds it: every text field a string, '' for none. */
export interface MedicationForm {
  name: string;
  generic_name: string;
  dose: string;
  dose_unit: string;
  frequency: string;
  route: string;
  category: MedicationCategory;
  prescriber: string;
  pharmacy: string;
  reason: string;
  start_date: string;
  end_date: string;
  active: boolean;
  notes: string;
}

export function emptyMedicationForm(): MedicationForm {
  return {
    name: '',
    generic_name: '',
    dose: '',
    dose_unit: '',
    frequency: '',
    route: '',
    category: 'prescription',
    prescriber: '',
    pharmacy: '',
    reason: '',
    start_date: localDateISO(),
    end_date: '',
    active: true,
    notes: '',
  };
}

export function medicationToForm(m: Medication): MedicationForm {
  return {
    name: m.name,
    generic_name: m.generic_name ?? '',
    dose: m.dose ?? '',
    dose_unit: m.dose_unit ?? '',
    frequency: FREQUENCIES[m.frequency ?? ''] ?? m.frequency ?? '',
    route: m.route ?? '',
    category: m.category,
    prescriber: m.prescriber ?? '',
    pharmacy: m.pharmacy ?? '',
    reason: m.reason ?? '',
    start_date: m.start_date ?? '',
    end_date: m.end_date ?? '',
    active: m.active,
    notes: m.notes ?? '',
  };
}

/** Form fields as the route takes them: an emptied one is `null`, which clears it. */
export function medicationFields(form: Partial<MedicationForm>): MedicationFields {
  const fields = textFields(form);
  if (form.frequency) fields.frequency = frequencyToken(form.frequency) || null;
  return fields as MedicationFields;
}
