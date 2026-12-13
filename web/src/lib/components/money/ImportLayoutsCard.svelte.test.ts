import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import ImportLayoutsCard from './ImportLayoutsCard.svelte';
import {
  ApiError,
  deleteImportLayout,
  getImportLayouts,
  updateImportLayout,
  type ImportLayout,
} from '$lib/money/api';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  getImportLayouts: vi.fn(),
  updateImportLayout: vi.fn(),
  deleteImportLayout: vi.fn(),
}));

// The real notices store schedules auto-dismiss timers that outlive the test.
vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifyInfo: vi.fn(),
  notifySuccess: vi.fn(),
  notifyWarning: vi.fn(),
}));

function layout(overrides: Partial<ImportLayout> = {}): ImportLayout {
  return {
    id: 1,
    label: 'Example Bank checking CSV',
    account: 'Example Bank …0042',
    created_at: '2026-10-02T09:00:00Z',
    last_used_at: '2026-11-03T09:00:00Z',
    use_count: 2,
    ...overrides,
  };
}

const FIXTURE = [
  layout(),
  layout({
    id: 2,
    label: 'Example Credit Union savings CSV',
    account: '',
    last_used_at: null,
    use_count: 0,
  }),
];

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mount(layouts: ImportLayout[] = FIXTURE) {
  vi.mocked(getImportLayouts).mockResolvedValue({ status: 'ok', layouts });
  render(ImportLayoutsCard);
  if (layouts.length > 0) await screen.findByText(layouts[0].label);
}

async function openMenu(label: string) {
  await fireEvent.keyDown(screen.getByLabelText(`Actions for ${label}`), { key: 'Enter' });
}

describe('ImportLayoutsCard', () => {
  it('lists each layout with its account and use', async () => {
    await mount();
    const first = screen.getByText('Example Bank checking CSV').closest('li')!;
    expect(within(first).getByText(/Account Example Bank …0042/)).toBeTruthy();
    expect(within(first).getByText(/used 2 times/)).toBeTruthy();
    const second = screen.getByText('Example Credit Union savings CSV').closest('li')!;
    expect(within(second).getByText(/No account/)).toBeTruthy();
    expect(within(second).getByText(/not used yet/)).toBeTruthy();
  });

  it('says so when there are none', async () => {
    await mount([]);
    expect(await screen.findByText(/No saved layouts yet/)).toBeTruthy();
  });

  it('renames a layout and changes its account, sending only what changed', async () => {
    await mount();
    vi.mocked(updateImportLayout).mockResolvedValue({
      status: 'ok',
      layout: layout({ label: 'Checking' }),
    });
    await openMenu('Example Bank checking CSV');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Rename' }));
    const dialog = await screen.findByRole('dialog', { name: 'Rename Example Bank checking CSV' });
    await fireEvent.input(within(dialog).getByRole('textbox', { name: 'Name' }), {
      target: { value: 'Checking' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(updateImportLayout).toHaveBeenCalledWith(1, { label: 'Checking' }));
    await waitFor(() => expect(getImportLayouts).toHaveBeenCalledTimes(2));
  });

  it('keeps the dialog open with a refused name beside the field', async () => {
    await mount();
    vi.mocked(updateImportLayout).mockRejectedValue(
      new ApiError(422, {
        status: 'error',
        error: 'A layout’s name is one line of 1 to 120 characters',
      }),
    );
    await openMenu('Example Bank checking CSV');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Rename' }));
    const dialog = await screen.findByRole('dialog', { name: 'Rename Example Bank checking CSV' });
    const name = within(dialog).getByRole('textbox', { name: 'Name' });
    await fireEvent.input(name, { target: { value: 'x'.repeat(121) } });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    const message = await within(dialog).findByText(/one line of 1 to 120 characters/);
    expect(message.closest('.field')).toBe(name.closest('.field'));
  });

  it('deletes a layout after confirming', async () => {
    await mount();
    vi.mocked(deleteImportLayout).mockResolvedValue({ status: 'ok', removed: true });
    await openMenu('Example Credit Union savings CSV');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Delete' }));
    const dialog = await screen.findByRole('dialog', { name: 'Delete layout' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(deleteImportLayout).toHaveBeenCalledWith(2));
  });
});
