import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import MonarchSwitch from './MonarchSwitch.svelte';
import {
  ApiError,
  applyMonarchSwitch,
  createImportAccount,
  getLedgerSettings,
  getMonarchIntake,
  planMonarchSwitch,
  type LedgerSettingsRow,
  type MonarchIntakeState,
  type SwitchPlan,
} from '$lib/money/api';

vi.mock('$app/paths', () => ({ base: '/istota' }));

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  applyMonarchSwitch: vi.fn(),
  createImportAccount: vi.fn(),
  getLedgerSettings: vi.fn(),
  getMonarchIntake: vi.fn(),
  planMonarchSwitch: vi.fn(),
  updateImportAccount: vi.fn(),
}));

vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifyInfo: vi.fn(),
  notifySuccess: vi.fn(),
  notifyWarning: vi.fn(),
}));

const COUNTS = {
  monarch_profiles: 0,
  import_accounts: 0,
  category_overrides: 0,
  bookings: { booked: 0, held: 0, removed: 0, diverged: 0, legacy: 0, excluded: 0 },
};

const LEDGERS: LedgerSettingsRow[] = ['household', 'studio'].map((name, i) => ({
  name,
  file: `${name}.beancount`,
  default: i === 0,
  archived_at: null,
  takes: 'none',
  tag: '',
  default_contra: '',
  hold_model_routing: true,
  counts: COUNTS,
}));

const LEGACY: MonarchIntakeState = {
  status: 'ok',
  intake_mode: 'profiles',
  conversion: { applied: false, convertible: 3 },
  backfill_through: null,
};

function plan(over: Partial<SwitchPlan> = {}): SwitchPlan {
  return {
    status: 'ok',
    dry_run: true,
    ready: true,
    problems: [],
    notices: [],
    cutover: '2026-12-10',
    household: 'household',
    routes: [
      {
        ledger: 'household',
        takes: 'all',
        tag: '',
        default_contra: '',
        hold_model_routing: true,
        books_from: null,
        adopts_profile: '',
      },
      {
        ledger: 'studio',
        takes: 'tagged',
        tag: 'business',
        default_contra: 'Equity:Owner-Contributions',
        hold_model_routing: true,
        books_from: '2026-12-10',
        adopts_profile: 'studio',
      },
    ],
    accounts: [
      {
        source_account: 'acc-1',
        label: 'Example Checking',
        seen: true,
        import_account_id: 4,
        enabled: true,
        ledgers: { household: 'Assets:Checking' },
        suggested: [],
        ready: true,
      },
    ],
    include_rules: [{ tag: 'Studio Business' }],
    rescope: [],
    first_sync: { fetched: 42 },
    resync: { rows: 0 },
    ...over,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getMonarchIntake).mockResolvedValue(LEGACY);
  vi.mocked(getLedgerSettings).mockResolvedValue({ status: 'ok', ledgers: LEDGERS });
  vi.mocked(planMonarchSwitch).mockResolvedValue(plan());
  vi.mocked(applyMonarchSwitch).mockResolvedValue({
    status: 'ok',
    dry_run: false,
    intake_mode: 'store',
    cutover: '2026-12-10',
    household: 'household',
    notices: [],
  });
  vi.mocked(createImportAccount).mockResolvedValue({
    status: 'ok',
    import_account: {
      id: 9,
      source: 'monarch-api',
      source_account: 'acc-2',
      label: 'Example Card',
      starts_on: null,
      ends_on: null,
      monarch_account: '',
      enabled: true,
      business: true,
      ledgers: { household: 'Liabilities:Card' },
      missing_ledgers: [],
    },
  });
});

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mount() {
  render(MonarchSwitch);
  await screen.findByRole('button', { name: 'Dry run' });
}

describe('MonarchSwitch', () => {
  it('shows the legacy path, what is left to convert, and links to the conversion', async () => {
    await mount();
    expect(screen.getByText(/3 to convert/)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Convert categories' }).getAttribute('href')).toBe(
      '/istota/money/settings/ledgers/convert',
    );
  });

  it('runs a dry run and lists what failed, with no way to switch', async () => {
    vi.mocked(planMonarchSwitch).mockResolvedValueOnce(
      plan({
        ready: false,
        problems: [
          {
            precondition: 'conversion',
            message: 'convert the Monarch category rules first (3 to convert)',
          },
        ],
      }),
    );
    await mount();
    await fireEvent.input(screen.getByLabelText(/Cutover/), { target: { value: '2026-12-10' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Dry run' }));
    await waitFor(() => expect(planMonarchSwitch).toHaveBeenCalledWith({ cutover: '2026-12-10' }));
    // The server writes it lowercase-first; shown alone, it starts a sentence.
    expect(
      await screen.findByText('Convert the Monarch category rules first (3 to convert)'),
    ).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Switch to the store' })).toHaveProperty(
      'disabled',
      true,
    );
  });

  it('says how to fix each failed check and links to where', async () => {
    vi.mocked(planMonarchSwitch).mockResolvedValueOnce(
      plan({
        ready: false,
        problems: [
          { precondition: 'conversion', message: 'convert the Monarch category rules first' },
          {
            precondition: 'accounts',
            message: 'map each Monarch account to an import account with a household account: X',
            accounts: ['X'],
          },
          {
            precondition: 'ledgerless_rules',
            message: '2 enabled rule(s) name no ledger',
            rule_ids: [1, 7],
          },
        ],
      }),
    );
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Dry run' }));
    // The facts row above links to the conversion as well.
    await screen.findByText(/so household can book it too/);
    for (const link of screen.getAllByRole('link', { name: 'Convert categories' })) {
      expect(link.getAttribute('href')).toBe('/istota/money/settings/ledgers/convert');
    }
    expect(
      screen.getByRole('link', { name: 'Go to the Monarch accounts' }).getAttribute('href'),
    ).toBe('#monarch-accounts');
    expect(screen.getByRole('link', { name: 'Open rule 7' }).getAttribute('href')).toBe(
      '/istota/money/settings/transactions?rule=7',
    );
    expect(screen.getByText(/open each rule and pick its ledger/)).toBeTruthy();
  });

  it('shows the plan and switches after confirming', async () => {
    await mount();
    await fireEvent.input(screen.getByLabelText(/Cutover/), { target: { value: '2026-12-10' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Dry run' }));
    expect(await screen.findByText(/42 transactions/)).toBeTruthy();
    expect(screen.getByText('#Studio Business')).toBeTruthy();
    const studio = screen.getByText('studio', { selector: 'dt' });
    expect(studio.nextElementSibling?.textContent).toMatch(/#business from 2026-12-10/);
    await fireEvent.click(screen.getByRole('button', { name: 'Switch to the store' }));
    const dialog = await screen.findByRole('dialog', { name: 'Switch Monarch to the store' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Switch' }));
    await waitFor(() => expect(applyMonarchSwitch).toHaveBeenCalledWith({ cutover: '2026-12-10' }));
    expect(getMonarchIntake).toHaveBeenCalledTimes(2);
  });

  it('warns when booking the stored transactions again did not finish', async () => {
    const { notifySuccess, notifyWarning } = await import('@minot/ui/stores/notices');
    vi.mocked(applyMonarchSwitch).mockResolvedValueOnce({
      status: 'partial',
      error: 'OSError: disk full',
      dry_run: false,
      intake_mode: 'store',
      cutover: '2026-12-10',
      household: 'household',
      notices: [],
    });
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Dry run' }));
    await screen.findByText(/42 transactions/);
    await fireEvent.click(screen.getByRole('button', { name: 'Switch to the store' }));
    const dialog = await screen.findByRole('dialog', { name: 'Switch Monarch to the store' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Switch' }));
    await waitFor(() => expect(notifyWarning).toHaveBeenCalled());
    expect(vi.mocked(notifyWarning).mock.calls[0][0]).toMatch(/The next sync finishes it/);
    expect(notifySuccess).not.toHaveBeenCalled();
  });

  it('shows a refused cutover as a sentence beside its field', async () => {
    vi.mocked(planMonarchSwitch).mockRejectedValueOnce(
      new ApiError(400, {
        error:
          'cutover must be on or before today: neither the old sync nor the store would book the days in between',
        field: 'cutover',
      }),
    );
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Dry run' }));
    expect(await screen.findByText(/^Cutover must be on or before today/)).toBeTruthy();
  });

  it('defaults the household to the one ledger that takes everything', async () => {
    vi.mocked(getLedgerSettings).mockResolvedValueOnce({
      status: 'ok',
      ledgers: LEDGERS.map((l) => (l.name === 'studio' ? { ...l, takes: 'all' as const } : l)),
    });
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Dry run' }));
    await waitFor(() =>
      expect(planMonarchSwitch).toHaveBeenCalledWith(
        expect.objectContaining({ household: 'studio' }),
      ),
    );
  });

  it('keeps the dialog open with the problems when the switch is refused', async () => {
    vi.mocked(applyMonarchSwitch).mockRejectedValueOnce(
      new ApiError(409, {
        error: 'refused',
        problems: [{ precondition: 'accounts', message: 'map each Monarch account first' }],
      }),
    );
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Dry run' }));
    await screen.findByText(/42 transactions/);
    await fireEvent.click(screen.getByRole('button', { name: 'Switch to the store' }));
    const dialog = await screen.findByRole('dialog', { name: 'Switch Monarch to the store' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Switch' }));
    expect(await within(dialog).findByText('Map each Monarch account first')).toBeTruthy();
  });

  it('maps an unmapped Monarch account to a new import account', async () => {
    vi.mocked(planMonarchSwitch).mockResolvedValueOnce(
      plan({
        ready: false,
        accounts: [
          {
            source_account: 'acc-2',
            label: 'Example Card',
            seen: true,
            import_account_id: null,
            enabled: null,
            ledgers: { household: 'Liabilities:ExampleCard', studio: 'Liabilities:Card' },
            suggested: ['household', 'studio'],
            ready: false,
          },
        ],
      }),
    );
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Dry run' }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Map Example Card' }));
    const dialog = await screen.findByRole('dialog', { name: 'Map Example Card' });
    expect((within(dialog).getByLabelText(/Account in household/) as HTMLInputElement).value).toBe(
      'Liabilities:ExampleCard',
    );
    await fireEvent.click(within(dialog).getByLabelText(/Business account/));
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(createImportAccount).toHaveBeenCalled());
    expect(vi.mocked(createImportAccount).mock.calls[0][0]).toEqual({
      source: 'monarch-api',
      source_account: 'acc-2',
      label: 'Example Card',
      enabled: true,
      business: true,
      ledgers: { household: 'Liabilities:ExampleCard', studio: 'Liabilities:Card' },
    });
    // The plan read before the mapping is stale now.
    expect(await screen.findByText(/run the dry run again/i)).toBeTruthy();
  });

  it('has no switch before a dry run', async () => {
    await mount();
    expect(screen.queryByRole('button', { name: 'Switch to the store' })).toBeNull();
  });

  it('says the switch is done once Monarch syncs into the store', async () => {
    vi.mocked(getMonarchIntake).mockResolvedValue({
      ...LEGACY,
      intake_mode: 'store',
      conversion: { applied: true, convertible: 0 },
      backfill_through: '2025-06-30',
    });
    render(MonarchSwitch);
    expect(await screen.findByText('Monarch syncs into the store')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Dry run' })).toBeNull();
  });
});
