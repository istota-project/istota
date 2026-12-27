import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor, within } from '@testing-library/svelte';
import PortfolioClassificationsCard from './PortfolioClassificationsCard.svelte';
import {
  autoClassifyPortfolio,
  getPortfolioClassifications,
  putPortfolioClassification,
  deletePortfolioClassification,
} from '$lib/money/api';
import type { PortfolioClassification } from '$lib/money/api';
import { selectName } from '$lib/test/select';

vi.mock('$lib/money/api', () => ({
  autoClassifyPortfolio: vi.fn(),
  getPortfolioClassifications: vi.fn(),
  putPortfolioClassification: vi.fn(),
  deletePortfolioClassification: vi.fn(),
}));

// The real notices store schedules auto-dismiss timers that outlive the test
// environment and surface as post-teardown errors in whichever file runs next.
vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifyInfo: vi.fn(),
  notifySuccess: vi.fn(),
}));

const mockedGet = vi.mocked(getPortfolioClassifications);
const mockedPut = vi.mocked(putPortfolioClassification);
const mockedAuto = vi.mocked(autoClassifyPortfolio);
vi.mocked(deletePortfolioClassification);

function cls(overrides: Partial<PortfolioClassification> = {}): PortfolioClassification {
  return {
    symbol: 'VTI',
    asset_class: 'Stocks',
    sub_class: 'Total Market',
    geography: 'US',
    source: 'seed',
    updated_at: '2026-07-01T00:00:00Z',
    ...overrides,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
});

// bits-ui overlays hold a body scroll lock whose reset runs after unmount;
// close anything open before cleanup so it cannot land after jsdom teardown.
afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mount(classifications: PortfolioClassification[]) {
  mockedGet.mockResolvedValue({ status: 'ok', classifications });
  const utils = render(PortfolioClassificationsCard);
  if (classifications.length > 0) {
    await screen.findByText(classifications[0].symbol);
  } else {
    await screen.findByText('No classifications yet.');
  }
  return utils;
}

async function openAdd() {
  await fireEvent.click(screen.getByRole('button', { name: 'Add symbol' }));
  return screen.findByRole('dialog', { name: 'Add symbol' });
}

describe('PortfolioClassificationsCard', () => {
  it('lists each symbol with its class, sub-class and geography', async () => {
    await mount([
      cls(),
      cls({ symbol: 'SGOV', asset_class: 'Fixed Income', sub_class: 'Short-Term' }),
    ]);
    const cells = within(screen.getByText('VTI').closest('tr')!).getAllByRole('cell');
    expect(cells[1].textContent).toContain('Stocks');
    expect(cells[2].textContent).toContain('Total Market');
    expect(cells[3].textContent).toContain('US');
  });

  it('offers dropdowns rather than free text for class, sub-class and geography', async () => {
    await mount([]);
    const dialog = await openAdd();
    expect(within(dialog).getByRole('button', { name: selectName('Asset class') })).toBeTruthy();
    expect(within(dialog).getByRole('button', { name: selectName('Sub-class') })).toBeTruthy();
    expect(within(dialog).getByRole('button', { name: selectName('Geography') })).toBeTruthy();
    // the symbol stays the one typed field
    expect(within(dialog).getAllByRole('textbox')).toHaveLength(1);
    expect(within(dialog).getByLabelText('Symbol')).toBeTruthy();
  });

  it('adds a classification from the picked values', async () => {
    await mount([]);
    mockedPut.mockResolvedValue({ status: 'ok', classification: cls() });
    const dialog = await openAdd();
    await fireEvent.input(within(dialog).getByLabelText('Symbol'), { target: { value: ' vti ' } });
    const trigger = within(dialog).getByRole('button', { name: selectName('Asset class') });
    await fireEvent.keyDown(trigger, { key: 'Enter' });
    // bits-ui select items commit on pointerup, not click, and jsdom
    // synthesizes neither from a click() call. A mouse, because jsdom's default
    // pointerType arms Select's iOS ghost-click guard and it eats the Add click.
    const option = await screen.findByRole('option', { name: 'Stocks' });
    await fireEvent.pointerDown(option, { pointerType: 'mouse' });
    await fireEvent.pointerUp(option, { pointerType: 'mouse' });
    await fireEvent.click(option);

    await fireEvent.click(within(dialog).getByRole('button', { name: 'Add symbol' }));
    await waitFor(() => expect(mockedPut).toHaveBeenCalled());
    expect(mockedPut.mock.calls[0]).toEqual([
      expect.stringMatching(/^vti$/i),
      { asset_class: 'Stocks', sub_class: '', geography: '' },
    ]);
  });

  it('opens a prefilled edit dialog from the kebab', async () => {
    await mount([cls()]);
    await fireEvent.keyDown(screen.getByLabelText('Actions for VTI'), { key: 'Enter' });
    await fireEvent.click(await screen.findByText('Edit'));
    const dialog = await screen.findByRole('dialog', { name: 'Edit VTI' });
    const trigger = within(dialog).getByRole('button', { name: selectName('Asset class') });
    expect(trigger.textContent).toContain('Stocks');
    expect(within(dialog).getByRole('button', { name: 'Save' })).toBeTruthy();
  });

  it('badges auto-classified rows but not seeded or user rows', async () => {
    await mount([
      cls({ symbol: 'VTI', source: 'seed' }),
      cls({ symbol: 'ZZZQ', source: 'auto' }),
      cls({ symbol: 'GOOG', source: 'user' }),
    ]);
    expect(screen.getAllByText('Auto', { selector: '.badge' })).toHaveLength(1);
  });

  it('runs the auto-classify card action and reloads the list', async () => {
    await mount([cls()]);
    mockedAuto.mockResolvedValue({
      status: 'ok',
      classified: [
        {
          symbol: 'ZZZQ',
          asset_class: 'Stocks',
          sub_class: 'Technology',
          geography: 'US',
          method: 'lookup',
        },
      ],
      unresolved: [],
    });
    mockedGet.mockClear();
    await fireEvent.click(screen.getByRole('button', { name: 'Auto-classify' }));
    expect(mockedAuto).toHaveBeenCalledOnce();
    // The list reloads so the new row and its badge appear.
    expect(mockedGet).toHaveBeenCalled();
  });
});
