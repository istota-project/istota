import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import LedgersCard from './LedgersCard.svelte';
import {
  ApiError,
  archiveLedger,
  checkLedger,
  createLedger,
  getLedgerRoutes,
  getLedgerSettings,
  getLedgers,
  getTags,
  replaceLedgerRoutes,
  setLedgerOrder,
  unarchiveLedger,
  type LedgerRoutesView,
  type LedgerSettingsRow,
} from '$lib/money/api';

vi.mock('$app/paths', () => ({ base: '/istota' }));

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  archiveLedger: vi.fn(),
  checkLedger: vi.fn(),
  createLedger: vi.fn(),
  getLedgerRoutes: vi.fn(),
  getLedgerSettings: vi.fn(),
  getLedgers: vi.fn(),
  getTags: vi.fn(),
  replaceLedgerRoutes: vi.fn(),
  setLedgerOrder: vi.fn(),
  unarchiveLedger: vi.fn(),
}));

vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifyInfo: vi.fn(),
  notifySuccess: vi.fn(),
  notifyWarning: vi.fn(),
}));

const BOOKINGS = { booked: 0, held: 0, removed: 0, diverged: 0, legacy: 0, excluded: 0 };

function row(over: Partial<LedgerSettingsRow>): LedgerSettingsRow {
  return {
    name: 'main',
    file: 'main.beancount',
    default: false,
    archived_at: null,
    takes: 'none',
    tag: '',
    default_contra: '',
    hold_model_routing: true,
    tax_ledger: false,
    show_transfers: false,
    counts: { monarch_profiles: 0, import_accounts: 0, category_overrides: 0, bookings: BOOKINGS },
    ...over,
  };
}

const LEDGERS: LedgerSettingsRow[] = [
  row({
    name: 'main',
    default: true,
    takes: 'all',
    counts: {
      monarch_profiles: 1,
      import_accounts: 2,
      category_overrides: 0,
      bookings: { ...BOOKINGS, booked: 12 },
    },
  }),
  row({ name: 'studio', file: 'studio.beancount' }),
  row({ name: 'old', file: 'old.beancount', archived_at: '2026-11-01T00:00:00Z' }),
];

// Nothing routes yet, so `main` takes everything by default.
const FALLBACK: LedgerRoutesView = {
  status: 'ok',
  routes: [],
  default_route: {
    ledger: 'main',
    takes: 'all',
    tag: '',
    default_contra: '',
    hold_model_routing: true,
  },
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getLedgerSettings).mockResolvedValue({ status: 'ok', ledgers: LEDGERS });
  vi.mocked(getLedgerRoutes).mockResolvedValue(FALLBACK);
  vi.mocked(getLedgers).mockResolvedValue(['main', 'studio']);
  vi.mocked(getTags).mockResolvedValue({
    status: 'ok',
    tags: [
      {
        id: 1,
        name: 'business',
        description: '',
        color: 'info',
        archived: false,
        created_at: '',
        updated_at: '',
      } as never,
    ],
  });
  vi.mocked(checkLedger).mockImplementation(async (opts) =>
    opts?.ledger === 'studio'
      ? { status: 'ok', message: '', error_count: 2, errors: ['a', 'b'] }
      : { status: 'ok', message: '', error_count: 0 },
  );
  vi.mocked(setLedgerOrder).mockResolvedValue({ status: 'ok', ledgers: LEDGERS });
  vi.mocked(replaceLedgerRoutes).mockResolvedValue({ ...FALLBACK, default_route: null });
  vi.mocked(createLedger).mockResolvedValue({
    status: 'ok',
    ledger: { name: 'travel', file: 'travel.beancount' },
  });
  vi.mocked(archiveLedger).mockResolvedValue({ status: 'ok' });
  vi.mocked(unarchiveLedger).mockResolvedValue({ status: 'ok' });
});

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mount() {
  render(LedgersCard);
  await screen.findByRole('heading', { name: 'main' });
}

async function pick(within_: HTMLElement, label: RegExp, optionName: string) {
  await fireEvent.keyDown(within(within_).getByRole('button', { name: label }), { key: 'Enter' });
  // bits-ui select items commit on pointerup, not click.
  const option = await screen.findByRole('option', { name: optionName });
  await fireEvent.pointerDown(option, { pointerType: 'mouse' });
  await fireEvent.pointerUp(option, { pointerType: 'mouse' });
  await fireEvent.click(option);
}

async function menuItem(ledger: string, label: string) {
  await fireEvent.keyDown(screen.getByLabelText(`Actions for ${ledger}`), { key: 'Enter' });
  return screen.findByRole('menuitem', { name: label });
}

describe('LedgersCard', () => {
  it('shows one line per ledger: what it takes, its file and what it booked', async () => {
    await mount();
    const main = screen.getByRole('heading', { name: 'main' }).closest('li')!;
    expect(within(main).getByText('Default')).toBeTruthy();
    expect(within(main).getByText('Everything')).toBeTruthy();
    expect(within(main).getByText('main.beancount')).toBeTruthy();
    expect(
      within(main)
        .getByText(/12 booked/)
        .textContent?.trim(),
    ).toBe('main.beancount · 12 booked');
    // What uses it is on the ledger's own page now.
    expect(within(main).queryByRole('link', { name: '2 import accounts' })).toBeNull();
    const studio = screen.getByRole('heading', { name: 'studio' }).closest('li')!;
    expect(within(studio).getByText('Nothing')).toBeTruthy();
    expect(await within(studio).findByText('2 errors')).toBeTruthy();
    expect(await within(main).findByText('Checks clean')).toBeTruthy();
  });

  it('keeps archived ledgers in their own group, with Unarchive', async () => {
    await mount();
    expect(screen.queryByRole('heading', { name: 'old' })).toBeNull();
    expect(screen.getByText('Archived (1)')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Unarchive' }));
    await waitFor(() => expect(unarchiveLedger).toHaveBeenCalledWith('old'));
  });

  it('moves a ledger down by writing the whole order', async () => {
    await mount();
    await fireEvent.click(await menuItem('main', 'Move down'));
    await waitFor(() => expect(setLedgerOrder).toHaveBeenCalledWith(['studio', 'main']));
    expect(getLedgers).toHaveBeenCalled();
  });

  it('writes the default route down when another ledger starts taking a tag', async () => {
    await mount();
    await fireEvent.click(await menuItem('studio', 'Edit'));
    const dialog = await screen.findByRole('dialog', { name: 'Edit studio' });
    await pick(dialog, /^Takes/, 'Transactions with a tag');
    await within(dialog).findByRole('button', { name: /^Tag/ });
    await pick(dialog, /^Tag/, '#business');
    await fireEvent.input(within(dialog).getByLabelText(/Default contra account/), {
      target: { value: 'Equity:Owner-Contributions' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(replaceLedgerRoutes).toHaveBeenCalled());
    expect(vi.mocked(replaceLedgerRoutes).mock.calls[0][0]).toEqual([
      { ledger: 'main', takes: 'all', tag: '', default_contra: '', hold_model_routing: true },
      {
        ledger: 'studio',
        takes: 'tagged',
        tag: 'business',
        default_contra: 'Equity:Owner-Contributions',
        hold_model_routing: true,
      },
    ]);
  });

  it('links each ledger to its own page and says what it takes from its cutover', async () => {
    vi.mocked(getLedgerSettings).mockResolvedValue({
      status: 'ok',
      ledgers: [
        LEDGERS[0],
        {
          ...LEDGERS[1],
          takes: 'tagged',
          tag: 'business',
          default_contra: 'Equity:Owner-Contributions',
        },
      ],
    });
    vi.mocked(getLedgerRoutes).mockResolvedValue({
      status: 'ok',
      routes: [
        {
          ledger: 'studio',
          takes: 'tagged',
          tag: 'business',
          default_contra: 'Equity:Owner-Contributions',
          hold_model_routing: true,
          books_from: '2026-12-01',
          adopts_profile: 'studio-monarch',
          archived_at: null,
          missing: false,
          tag_archived: false,
        },
      ],
      default_route: null,
    });
    await mount();
    const studio = screen.getByRole('heading', { name: 'studio' }).closest('li')!;
    expect(within(studio).getByRole('link', { name: 'studio' }).getAttribute('href')).toBe(
      '/istota/money/settings/ledgers/ledger?name=studio',
    );
    expect(within(studio).getByText('Tagged #business from 2026-12-01')).toBeTruthy();
    expect(within(studio).queryByText(/studio-monarch/)).toBeNull();

    await fireEvent.click(await menuItem('studio', 'Edit'));
    const dialog = await screen.findByRole('dialog', { name: 'Edit studio' });
    expect((within(dialog).getByLabelText(/Books from/) as HTMLInputElement).value).toBe(
      '2026-12-01',
    );
    await fireEvent.input(within(dialog).getByLabelText(/Books from/), { target: { value: '' } });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(replaceLedgerRoutes).toHaveBeenCalled());
    expect(vi.mocked(replaceLedgerRoutes).mock.calls[0][0]).toEqual([
      {
        ledger: 'studio',
        takes: 'tagged',
        tag: 'business',
        default_contra: 'Equity:Owner-Contributions',
        hold_model_routing: true,
        books_from: null,
      },
    ]);
  });

  it('puts a refused route field beside its input', async () => {
    vi.mocked(replaceLedgerRoutes).mockRejectedValueOnce(
      new ApiError(400, { error: 'not an account', field: 'routes[1].default_contra' }),
    );
    await mount();
    await fireEvent.click(await menuItem('main', 'Edit'));
    const dialog = await screen.findByRole('dialog', { name: 'Edit main' });
    await fireEvent.input(within(dialog).getByLabelText(/Default contra account/), {
      target: { value: 'nope' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    expect(await within(dialog).findByText('not an account')).toBeTruthy();
  });

  it('lists what keeps a ledger from being archived', async () => {
    vi.mocked(archiveLedger).mockRejectedValueOnce(
      new ApiError(409, {
        error: 'in use',
        references: [
          { kind: 'monarch_profile', name: 'household' },
          { kind: 'bookings', count: 3 },
        ],
      }),
    );
    await mount();
    await fireEvent.click(await menuItem('main', 'Archive'));
    const dialog = await screen.findByRole('dialog', { name: 'Archive ledger' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Archive' }));
    expect(
      await within(dialog).findByText('The Monarch profile household books into it.'),
    ).toBeTruthy();
    expect(
      within(dialog).getByText('3 imported transactions are booked or held in it.'),
    ).toBeTruthy();
    expect(within(dialog).getByRole('button', { name: 'Archive' })).toHaveProperty(
      'disabled',
      true,
    );
  });

  it('adds a ledger from the starter chart', async () => {
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Add ledger' }));
    const dialog = await screen.findByRole('dialog', { name: 'Add ledger' });
    await fireEvent.input(within(dialog).getByLabelText(/Name/), { target: { value: 'Travel' } });
    await pick(dialog, /^Starting chart/, 'Starter chart of accounts');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Add ledger' }));
    await waitFor(() =>
      expect(createLedger).toHaveBeenCalledWith({
        name: 'travel',
        title: undefined,
        currency: undefined,
        starter: true,
      }),
    );
  });
});
