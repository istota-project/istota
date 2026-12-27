import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import TaxRatesCard from './TaxRatesCard.svelte';
import PayrollRatesCard from './PayrollRatesCard.svelte';
import { deleteTaxSchedule, putTaxSchedule, putTaxYearRates } from '$lib/money/api';

vi.mock('$lib/money/api', () => ({
  deleteTaxSchedule: vi.fn(),
  putTaxSchedule: vi.fn(),
  putTaxYearRates: vi.fn(),
}));
vi.mock('@minot/ui/stores/notices', () => ({ notifyError: vi.fn(), notifySuccess: vi.fn() }));

const PROVENANCE = {
  year: 2026,
  requested_year: 2026,
  is_fallback: false,
  is_stale: false,
  overridden: false,
  source: 'Example rates notice',
  source_url: '',
  verified_on: '2026-12-01',
};
const BRACKETS = [
  [0, 0.1],
  [24800, 0.093],
];
const onSaved = vi.fn();

beforeEach(() => vi.clearAllMocks());
afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

function mount(overridden = { deduction: false, brackets: false }) {
  render(TaxRatesCard, {
    title: 'Federal rates',
    jurisdiction: 'federal',
    taxYear: 2026,
    filingStatus: 'mfj',
    standardDeduction: { value: 32200, overridden: overridden.deduction },
    brackets: { value: BRACKETS, overridden: overridden.brackets },
    provenance: PROVENANCE,
    onSaved,
  });
}

async function openEdit(title: string) {
  await fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
  return screen.findByRole('dialog', { name: `Edit ${title}` });
}

const save = (dialog: HTMLElement) =>
  fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));

describe('TaxRatesCard', () => {
  it('shows the deduction and the brackets, with no field until Edit', () => {
    mount();
    expect(screen.getByText('$32,200')).toBeTruthy();
    expect(screen.getByRole('cell', { name: '$24,800' })).toBeTruthy();
    expect(screen.getByRole('cell', { name: '9.3%' })).toBeTruthy();
    expect(screen.queryByRole('spinbutton')).toBeNull();
    expect(screen.queryByText('Edited')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Revert' })).toBeNull();
  });

  it('writes only the field that changed', async () => {
    mount();
    const dialog = await openEdit('Federal rates');
    await fireEvent.input(within(dialog).getByLabelText('Bracket 2 rate, percent'), {
      target: { value: '9.5' },
    });
    await save(dialog);
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(putTaxSchedule).toHaveBeenCalledWith(2026, 'federal', 'mfj', {
      brackets: [
        [0, 0.1],
        [24800, 0.095],
      ],
    });
  });

  it('writes nothing for an unchanged save', async () => {
    mount();
    await save(await openEdit('Federal rates'));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(putTaxSchedule).not.toHaveBeenCalled();
    expect(deleteTaxSchedule).not.toHaveBeenCalled();
  });

  it('clears one override and keeps the other', async () => {
    mount({ deduction: true, brackets: true });
    const dialog = await openEdit('Federal rates');
    await fireEvent.input(within(dialog).getByLabelText(/^Standard deduction/), {
      target: { value: '' },
    });
    await save(dialog);
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(putTaxSchedule).toHaveBeenCalledWith(2026, 'federal', 'mfj', {
      standard_deduction: null,
    });
  });

  it('deletes the row when the last override is cleared', async () => {
    mount({ deduction: true, brackets: false });
    const dialog = await openEdit('Federal rates');
    await fireEvent.input(within(dialog).getByLabelText(/^Standard deduction/), {
      target: { value: '' },
    });
    await save(dialog);
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(deleteTaxSchedule).toHaveBeenCalledWith(2026, 'federal', 'mfj');
    expect(putTaxSchedule).not.toHaveBeenCalled();
  });

  it('reverts to the shipped figures once confirmed', async () => {
    mount({ deduction: true, brackets: false });
    expect(screen.getByText('Edited')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Revert' }));
    const dialog = await screen.findByRole('dialog');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Use shipped figures' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(deleteTaxSchedule).toHaveBeenCalledWith(2026, 'federal', 'mfj');
  });
});

describe('PayrollRatesCard', () => {
  function mountPayroll() {
    render(PayrollRatesCard, {
      taxYear: 2026,
      rates: {
        ss_wage_base: { value: 184500, overridden: false },
        ss_rate: { value: 0.124, overridden: false },
        medicare_rate: { value: 0.029, overridden: true },
        se_taxable_fraction: { value: 0.9235, overridden: false },
      },
      provenance: PROVENANCE,
      onSaved,
    });
  }

  it('shows the rates as percentages', () => {
    mountPayroll();
    expect(screen.getByText('$184,500')).toBeTruthy();
    expect(screen.getByText('92.35%')).toBeTruthy();
    expect(screen.getByText('Edited')).toBeTruthy();
  });

  it('stores a typed percentage as a fraction, and a cleared field as null', async () => {
    mountPayroll();
    const dialog = await openEdit('Payroll rates');
    await fireEvent.input(within(dialog).getByLabelText(/^Social Security rate/), {
      target: { value: '12.5' },
    });
    await fireEvent.input(within(dialog).getByLabelText(/^Medicare rate/), {
      target: { value: '' },
    });
    await save(dialog);
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(putTaxYearRates).toHaveBeenCalledWith(2026, { ss_rate: 0.125, medicare_rate: null });
  });

  it('refuses a percentage over 100', async () => {
    mountPayroll();
    const dialog = await openEdit('Payroll rates');
    await fireEvent.input(within(dialog).getByLabelText(/^Medicare rate/), {
      target: { value: '290' },
    });
    expect(await within(dialog).findByText('Enter 0 to 100 percent.')).toBeTruthy();
    expect(within(dialog).getByRole('button', { name: 'Save' })).toHaveProperty('disabled', true);
  });
});
