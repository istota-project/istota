import '@testing-library/jest-dom/vitest';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

vi.mock('$app/paths', () => ({ base: '/istota' }));
vi.mock('$lib/money/api', async (original) => ({
  ...(await original<typeof import('$lib/money/api')>()),
  getBusinessSettings: vi.fn(),
  getRevenueRegister: vi.fn(),
}));

import Page from './+page.svelte';
import {
  getBusinessSettings,
  getRevenueRegister,
  type BusinessSettingsResponse,
  type ExemptLimitStatus,
  type RevenueRegisterResponse,
  type RevenueRegisterRow,
} from '$lib/money/api';

const year = new Date().getFullYear();

function row(overrides: Partial<RevenueRegisterRow>): RevenueRegisterRow {
  return {
    lp: 1,
    revenue_date: `${year}-01-31`,
    entry_date: `${year}-01-31`,
    document: `FV/1/${year}`,
    client: 'Alpine Research Foundation',
    currency: 'PLN',
    amount: '1000.00',
    rate: null,
    amount_pln: '1000.00',
    by_rate: { '12': '1000.00' },
    note: '',
    flagged: false,
    ...overrides,
  };
}

function limit(overrides: Partial<ExemptLimitStatus> = {}): ExemptLimitStatus {
  return {
    entity: 'jdg',
    year,
    limit: '240000.00',
    full_limit: '240000',
    prorated: false,
    used: '100000.00',
    pending: '0.00',
    total: '100000.00',
    percent: '41.7',
    level: 'ok',
    limit_year: year,
    fallback: false,
    source: 'art. 113 ust. 1',
    checked: '2026-12-21',
    ...overrides,
  };
}

function answer(overrides: Partial<RevenueRegisterResponse> = {}): RevenueRegisterResponse {
  return {
    status: 'ok',
    entity: 'jdg',
    entity_name: 'Jan Testowy Consulting',
    year,
    rates: ['17', '15', '14', '12.5', '12', '10', '8.5', '5.5', '3'],
    rows: [
      row({}),
      row({
        lp: 2,
        document: `FV/2/${year}`,
        by_rate: { '8.5': '600.00', '?': '400.00' },
        note: 'missing ryczałt rate',
        flagged: true,
      }),
    ],
    totals: {
      by_rate: { '12': '1000.00', '8.5': '600.00', '?': '400.00' },
      total: '2000.00',
      unconverted: 0,
    },
    exempt_limit: limit(),
    ...overrides,
  };
}

function entities(): BusinessSettingsResponse {
  return {
    status: 'ok',
    entities: [
      { key: 'llc', name: 'Plain LLC', jurisdiction: '' },
      { key: 'jdg', name: 'Jan Testowy Consulting', jurisdiction: 'PL' },
    ],
    services: [],
    defaults: null,
  } as unknown as BusinessSettingsResponse;
}

afterEach(() => {
  cleanup();
  vi.mocked(getBusinessSettings).mockReset();
  vi.mocked(getRevenueRegister).mockReset();
});

describe('the revenue register page', () => {
  it('reads the Polish entity, lists flagged rows first and offers the CSV', async () => {
    vi.mocked(getBusinessSettings).mockResolvedValue(entities());
    vi.mocked(getRevenueRegister).mockResolvedValue(answer());
    const { container } = render(Page);

    await waitFor(() => expect(screen.getByText(`FV/2/${year}`)).toBeInTheDocument());
    expect(getRevenueRegister).toHaveBeenCalledWith('jdg', undefined);
    const documents = [...container.querySelectorAll('.record-row .reg-document')].map(
      (el) => el.textContent,
    );
    expect(documents).toEqual([`FV/2/${year}`, `FV/1/${year}`]);
    expect(screen.getByText('missing ryczałt rate')).toBeInTheDocument();
    expect(screen.getByText('2 entries (1 to check)')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /CSV/ })).toHaveAttribute(
      'href',
      '/istota/api/money/revenue-register?entity=jdg&format=csv',
    );
    expect(screen.getByText(/Exempt sales in/)).toBeInTheDocument();
  });

  it('warns near the exemption limit', async () => {
    vi.mocked(getBusinessSettings).mockResolvedValue(entities());
    vi.mocked(getRevenueRegister).mockResolvedValue(
      answer({ exempt_limit: limit({ percent: '80.4', level: 'warning', total: '192960.00' }) }),
    );
    render(Page);
    await waitFor(() =>
      expect(
        screen.getByText(`Jan Testowy Consulting: 80.4% of the ${year} VAT exemption limit`),
      ).toBeInTheDocument(),
    );
  });

  it.each(['ok', 'warning', 'over'] as const)(
    "says an earlier year's limit is used at level %s",
    async (level) => {
      vi.mocked(getBusinessSettings).mockResolvedValue(entities());
      vi.mocked(getRevenueRegister).mockResolvedValue(
        answer({ exempt_limit: limit({ level, fallback: true, limit_year: year - 1 }) }),
      );
      render(Page);
      expect(
        await screen.findByText(
          new RegExp(`The limit for ${year} is not in Istota's data yet; this uses ${year - 1}'s`),
        ),
      ).toBeInTheDocument();
    },
  );

  it('reloads for one year and links its CSV', async () => {
    vi.mocked(getBusinessSettings).mockResolvedValue(entities());
    vi.mocked(getRevenueRegister).mockResolvedValue(answer());
    render(Page);
    await waitFor(() => expect(getRevenueRegister).toHaveBeenCalledTimes(1));
    const trigger = await screen.findByLabelText('Year');
    await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
    await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
    await fireEvent.click(trigger);
    const option = await screen.findByRole('option', { name: String(year - 1) });
    await fireEvent.pointerUp(option, { pointerType: 'mouse', button: 0 });
    await fireEvent.click(option);
    await waitFor(() => expect(getRevenueRegister).toHaveBeenLastCalledWith('jdg', year - 1));
    expect(await screen.findByRole('link', { name: /CSV/ })).toHaveAttribute(
      'href',
      `/istota/api/money/revenue-register?entity=jdg&year=${year - 1}&format=csv`,
    );
  });

  it('says so when no entity is Polish', async () => {
    vi.mocked(getBusinessSettings).mockResolvedValue({
      ...entities(),
      entities: [{ key: 'llc', name: 'Plain LLC', jurisdiction: '' }],
    } as unknown as BusinessSettingsResponse);
    render(Page);
    await waitFor(() =>
      expect(screen.getByText(/No entity has a Polish jurisdiction/)).toBeInTheDocument(),
    );
    expect(getRevenueRegister).not.toHaveBeenCalled();
  });
});
