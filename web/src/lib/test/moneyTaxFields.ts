import type { ClientConfigRow, EntityRow, ServiceRow } from '$lib/money/api';

/** The tax fields of each invoicing record at the store's defaults, for test rows. */

type EntityTax = Pick<
  EntityRow,
  | 'jurisdiction'
  | 'tax_id'
  | 'vat_id'
  | 'vat_status'
  | 'exemption_basis'
  | 'number_pattern'
  | 'bank_iban'
  | 'bank_swift'
  | 'business_start'
  | 'vat_account'
>;
type ClientTax = Pick<
  ClientConfigRow,
  | 'country'
  | 'tax_id'
  | 'vat_id'
  | 'is_business'
  | 'currency'
  | 'vat_treatment'
  | 'invoice_language'
>;
type ServiceTax = Pick<ServiceRow, 'vat_rate' | 'unit' | 'pkwiu' | 'ryczalt_rate'>;

export const ENTITY_TAX: EntityTax = {
  jurisdiction: '',
  tax_id: '',
  vat_id: '',
  vat_status: '',
  exemption_basis: '',
  number_pattern: '',
  bank_iban: '',
  bank_swift: '',
  business_start: '',
  vat_account: '',
};

export const CLIENT_TAX: ClientTax = {
  country: '',
  tax_id: '',
  vat_id: '',
  is_business: true,
  currency: '',
  vat_treatment: '',
  invoice_language: 'en',
};

export const SERVICE_TAX: ServiceTax = { vat_rate: '', unit: '', pkwiu: '', ryczalt_rate: '' };
