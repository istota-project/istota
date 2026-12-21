import type { SelectOption } from '@minot/ui';

/**
 * The choices behind the tax fields on the entity, client and service forms
 * (spec money-currencies-and-eu-invoice-content, section 4). The values are
 * the closed sets `money/core/vat.py` holds; the store refuses anything else,
 * so these lists only label them.
 */

export const JURISDICTION_OPTIONS: SelectOption[] = [
  { value: '', label: 'None' },
  { value: 'US', label: 'United States' },
  { value: 'PL', label: 'Poland' },
];

export const VAT_STATUS_OPTIONS: SelectOption[] = [
  { value: '', label: 'Not set' },
  { value: 'exempt_subjective', label: 'Exempt (art. 113)' },
  { value: 'registered', label: 'VAT registered' },
];

export const DEFAULT_EXEMPTION_BASIS = 'art. 113 ust. 1 ustawy o VAT';

/** `vat.DEFAULT_VAT_ACCOUNT`: where VAT books when the entity names no account. */
export const DEFAULT_VAT_ACCOUNT = 'Liabilities:VAT:Payable';

export const VAT_TREATMENT_OPTIONS: SelectOption[] = [
  { value: '', label: 'Automatic' },
  { value: '23', label: '23%' },
  { value: '8', label: '8%' },
  { value: '5', label: '5%' },
  { value: '0_KR', label: '0% (domestic)' },
  { value: 'zw', label: 'Exempt (zw)' },
  { value: 'np_I', label: 'Not taxed in Poland (np)' },
  { value: 'np_II', label: 'Not taxed in Poland, EU reverse charge (np)' },
];

export const INVOICE_LANGUAGE_OPTIONS: SelectOption[] = [
  { value: 'en', label: 'English' },
  { value: 'pl', label: 'Polish' },
  { value: 'pl-en', label: 'Polish and English' },
];

export const SERVICE_VAT_RATE_OPTIONS: SelectOption[] = [
  { value: '', label: 'Default (23%)' },
  { value: '23', label: '23%' },
  { value: '8', label: '8%' },
  { value: '5', label: '5%' },
  { value: '0', label: '0%' },
];

/** A manual line's rates: unset is 23% there, so it is listed once, as 23%. */
export const MANUAL_LINE_VAT_RATE_OPTIONS: SelectOption[] = [
  { value: '', label: '23%' },
  ...SERVICE_VAT_RATE_OPTIONS.filter((option) => !['', '23'].includes(option.value)),
];

export const RYCZALT_RATE_OPTIONS: SelectOption[] = [
  { value: '', label: 'Not set' },
  ...['17', '15', '14', '12.5', '12', '10', '8.5', '5.5', '3'].map((rate) => ({
    value: rate,
    label: `${rate}%`,
  })),
];

/** The unit a service prints when it names none, by billing type. */
export function defaultUnit(type: string): string {
  return type === 'hours' ? 'h' : type === 'days' ? 'd' : 'szt.';
}

const NIP_WEIGHTS = [6, 5, 7, 2, 3, 4, 5, 6, 7];

/**
 * The NIP check digit rule, mirroring `vat.valid_nip` so the message lands on
 * the field; the store makes the same check and is the one that counts.
 * Dashes and spaces are ignored, as the store strips them.
 */
export function nipError(value: string): string {
  const digits = value.replace(/[\s-]/g, '');
  if (!digits) return '';
  if (!/^\d{10}$/.test(digits)) return 'Expected 10 digits';
  const sum = NIP_WEIGHTS.reduce((total, weight, i) => total + weight * Number(digits[i]), 0);
  return sum % 11 === Number(digits[9]) ? '' : 'The check digit does not match';
}

const PKWIU_RE = /^\d{2}(\.\d{1,2}){0,3}(\.\d)?$/;

export function pkwiuError(value: string): string {
  const trimmed = value.trim();
  return !trimmed || PKWIU_RE.test(trimmed) ? '' : 'Expected a code like 62.02.30.0';
}
