import { describe, expect, it } from 'vitest';
import type { EntityRow, ExemptLimitStatus, GeneratedInvoice } from './api';
import { exemptLimitWarnings } from './exemptLimit';

function status(overrides: Partial<ExemptLimitStatus>): ExemptLimitStatus {
  return {
    entity: 'jdg',
    year: 2027,
    limit: '240000.00',
    full_limit: '240000',
    prorated: false,
    used: '180000.00',
    pending: '0.00',
    total: '180000.00',
    percent: '75.0',
    level: 'ok',
    limit_year: 2027,
    fallback: false,
    source: 'art. 113 ust. 1',
    checked: '2026-12-21',
    ...overrides,
  };
}

function invoice(number: string, exempt_limit: ExemptLimitStatus | null): GeneratedInvoice {
  return {
    invoice_number: number,
    client_key: 'krak',
    client: 'Krakowska Pracownia',
    group: 'consulting',
    items: 1,
    total: 1000,
    currency: 'PLN',
    terms: '14',
    entry_uids: [],
    entry_descriptions: [],
    exempt_limit,
  };
}

const entities = [{ key: 'jdg', name: 'Jan Testowy Consulting' }] as EntityRow[];

describe('exemptLimitWarnings', () => {
  it('reads the running total off the last invoice of the preview', () => {
    const warnings = exemptLimitWarnings(
      [
        invoice('FV/1/2027', status({ pending: '1000.00', total: '181000.00', percent: '75.4' })),
        invoice('INV-000001', null),
        invoice(
          'FV/2/2027',
          status({ pending: '13000.00', total: '193000.00', percent: '80.4', level: 'warning' }),
        ),
      ],
      entities,
    );
    expect(warnings).toHaveLength(1);
    expect(warnings[0].variant).toBe('warn');
    expect(warnings[0].title).toBe('Jan Testowy Consulting: 80.4% of the 2027 VAT exemption limit');
    expect(warnings[0].body).toContain('193,000.00 PLN of 240,000.00 PLN');
  });

  it('says nothing below 80% and names the refusal past the limit', () => {
    expect(exemptLimitWarnings([invoice('FV/1/2027', status({}))], entities)).toEqual([]);
    const [over] = exemptLimitWarnings(
      [invoice('FV/1/2027', status({ level: 'over', total: '241000.00', percent: '100.4' }))],
      entities,
    );
    expect(over.variant).toBe('danger');
    expect(over.body).toContain('switch the entity to registered for VAT first');
  });
});
