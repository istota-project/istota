import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor, within } from '@testing-library/svelte';
import { notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
import TagsCard from './TagsCard.svelte';
import { ApiError, createTag, getTags, updateTag, type Tag } from '$lib/money/api';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  getTags: vi.fn(),
  createTag: vi.fn(),
  updateTag: vi.fn(),
  deleteTag: vi.fn(),
}));

// The real notices store schedules auto-dismiss timers that outlive the test
// environment and surface as post-teardown errors in whichever file runs next.
vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifyInfo: vi.fn(),
  notifySuccess: vi.fn(),
  notifyWarning: vi.fn(),
}));

function tag(overrides: Partial<Tag> = {}): Tag {
  return {
    id: 1,
    name: 'business',
    color: 'info',
    description: 'Spending for the consulting business.',
    archived: false,
    origin: 'seed',
    rule_count: 0,
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-01T00:00:00Z',
    ...overrides,
  };
}

const FIXTURE = [
  tag({ id: 1, rule_count: 2 }),
  tag({ id: 2, name: 'travel', color: 'success', description: '', origin: 'user' }),
];

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mount(tags: Tag[] = FIXTURE) {
  vi.mocked(getTags).mockResolvedValue({ status: 'ok', tags });
  render(TagsCard);
  await screen.findByText(`#${tags[0].name}`);
}

async function openMenu(name: string) {
  await fireEvent.keyDown(screen.getByLabelText(`Actions for #${name}`), { key: 'Enter' });
}

describe('TagsCard', () => {
  it('lists each tag with its description and the rules that add it', async () => {
    await mount();
    const row = screen.getByText('#business').closest('tr')!;
    expect(within(row).getByText('Spending for the consulting business.')).toBeTruthy();
    expect(within(row).getByRole('cell', { name: '2' })).toBeTruthy();
    const travel = screen.getByText('#travel').closest('tr')!;
    expect(within(travel).getByText('No description')).toBeTruthy();
    expect(within(travel).getByRole('cell', { name: '0' })).toBeTruthy();
  });

  it('disables Delete for a tag rules add, and says how many', async () => {
    await mount();
    await openMenu('business');
    const item = await screen.findByRole('menuitem', { name: 'Delete' });
    expect(item.getAttribute('aria-disabled')).toBe('true');
    expect(item.getAttribute('title')).toBe('Added by 2 rules. Archive it instead.');
  });

  it('adds a tag', async () => {
    await mount();
    vi.mocked(createTag).mockResolvedValue({ status: 'ok', tag: tag({ id: 3, name: 'gift' }) });
    await fireEvent.click(screen.getByRole('button', { name: 'Add tag' }));
    const dialog = await screen.findByRole('dialog', { name: 'Add tag' });
    await fireEvent.input(within(dialog).getByRole('textbox', { name: 'Name' }), {
      target: { value: 'gift' },
    });
    await fireEvent.input(within(dialog).getByRole('textbox', { name: /^Description/ }), {
      target: { value: 'Bought for somebody else.' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(createTag).toHaveBeenCalledWith({
        name: 'gift',
        color: 'neutral',
        description: 'Bought for somebody else.',
      }),
    );
  });

  it('shows a refused name beside the name field', async () => {
    await mount();
    vi.mocked(createTag).mockRejectedValue(
      new ApiError(400, {
        status: 'error',
        error: 'tags may contain letters, digits and - _ / . only',
        field: 'name',
      }),
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Add tag' }));
    const dialog = await screen.findByRole('dialog', { name: 'Add tag' });
    const name = within(dialog).getByRole('textbox', { name: 'Name' });
    await fireEvent.input(name, { target: { value: 'two words' } });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    const message = await within(dialog).findByText(
      'tags may contain letters, digits and - _ / . only',
    );
    expect(message.closest('.field')).toBe(name.closest('.field'));
  });

  it('renames a tag rules add', async () => {
    await mount();
    vi.mocked(updateTag).mockResolvedValue({
      status: 'ok',
      tag: { ...FIXTURE[0], name: 'consulting' },
      // The booking pass refused studio, but the text pass reached its entries.
      booking: { failed: { studio: ['bean-check failed'] } } as never,
      entries: { rebooked: 0, in_place: 1, left: [] },
    });
    await openMenu('business');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
    const dialog = await screen.findByRole('dialog', { name: 'Edit #business' });
    const name = within(dialog).getByRole('textbox', { name: 'Name' }) as HTMLInputElement;
    expect(name.disabled).toBe(false);
    await fireEvent.input(name, { target: { value: 'consulting' } });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(updateTag).toHaveBeenCalledWith(1, {
        name: 'consulting',
        color: 'info',
        description: 'Spending for the consulting business.',
      }),
    );
    expect(notifySuccess).toHaveBeenCalledWith('Saved #consulting', expect.anything());
  });

  it('warns when a ledger refused the rename', async () => {
    await mount();
    vi.mocked(updateTag).mockResolvedValue({
      status: 'ok',
      tag: { ...FIXTURE[0], name: 'consulting' },
      booking: { failed: { studio: ['bean-check failed'] } } as never,
      entries: {
        rebooked: 0,
        in_place: 0,
        left: [
          { ledger: 'studio', entry: 'e-1', reason: 'invalid' },
          { ledger: 'archive', entry: '', reason: 'unreadable' },
        ],
      },
    });
    await openMenu('business');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
    const dialog = await screen.findByRole('dialog', { name: 'Edit #business' });
    const name = within(dialog).getByRole('textbox', { name: 'Name' });
    await fireEvent.input(name, { target: { value: 'consulting' } });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(notifyWarning).toHaveBeenCalledWith(
        'Renamed #business to #consulting, but entries in studio still read #business, and archive could not be checked.',
        expect.anything(),
      ),
    );
  });
});
