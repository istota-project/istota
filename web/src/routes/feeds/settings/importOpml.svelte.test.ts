import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { render, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/svelte';

/**
 * An OPML import reads the list again, which drops what the page holds unsaved
 * (ISSUE-1401).
 */

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {
  exportOpmlUrl: vi.fn(() => '/istota/api/feeds/opml'),
});

import { get } from 'svelte/store';

import { getFeedsConfig, getModuleServices, importOpml, putFeedsConfig } from '$lib/api';
import { headerSave } from '@minot/ui/stores/headerSave';
import Page from './+page.svelte';

afterEach(cleanup);

const stored = (revision: string, title: string) =>
  ({
    config: { settings: {}, categories: [{ slug: 'blogs', title }], feeds: [] },
    revision,
    diagnostics: null,
    feed_state: [],
  }) as never;

const imported = {
  status: 'ok',
  feeds_added: 1,
  feeds_updated: 0,
  feeds_skipped: 0,
  categories_added: 0,
  rewritten_bridger_urls: 0,
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getModuleServices).mockResolvedValue({ module_enabled: true, services: [] } as never);
  vi.mocked(getFeedsConfig).mockResolvedValue(stored('rev-1', 'Blogs'));
  vi.mocked(importOpml).mockImplementation(async () => {
    vi.mocked(getFeedsConfig).mockResolvedValue(stored('rev-2', 'Imported'));
    return imported;
  });
  vi.mocked(putFeedsConfig).mockResolvedValue({
    status: 'ok',
    revision: 'rev-3',
    sync: { categories_added: 0, feeds_added: 0, feeds_updated: 0 },
  });
});

const titleInput = () => screen.getByLabelText('Title for blogs');
const typeTitle = (value: string) => fireEvent.input(titleInput(), { target: { value } });

async function mountPage() {
  const { container } = render(Page);
  await screen.findByRole('button', { name: '+ Add category' });
  return () =>
    fireEvent.change(container.querySelector('input[type="file"]')!, {
      target: { files: [new File(['<opml/>'], 'feeds.opml')] },
    });
}

describe('an OPML import', () => {
  it('asks before it drops unsaved edits, and Cancel keeps them', async () => {
    const pickFile = await mountPage();
    await typeTitle('Mine');
    await pickFile();

    const dialog = await screen.findByRole('dialog', { name: 'Import OPML' });
    expect(importOpml).not.toHaveBeenCalled();
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(importOpml).not.toHaveBeenCalled();
    expect(titleInput()).toHaveValue('Mine');
  });

  it('imports once the edits are given up', async () => {
    const pickFile = await mountPage();
    await typeTitle('Mine');
    await pickFile();
    const dialog = await screen.findByRole('dialog', { name: 'Import OPML' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Discard and import' }));
    await waitFor(() => expect(titleInput()).toHaveValue('Imported'));
    expect(importOpml).toHaveBeenCalledOnce();
  });

  it('asks nothing without edits, and the next save sends the new revision', async () => {
    const pickFile = await mountPage();
    await pickFile();
    await waitFor(() => expect(titleInput()).toHaveValue('Imported'));
    expect(screen.queryByRole('dialog')).toBeNull();

    await typeTitle('After');
    await get(headerSave)!.save();
    expect(vi.mocked(putFeedsConfig).mock.calls[0][1]).toBe('rev-2');
  });

  it('says how many entries of the file were left out', async () => {
    vi.mocked(importOpml).mockResolvedValue({ ...imported, feeds_skipped: 2 });
    const pickFile = await mountPage();
    await pickFile();
    expect(await screen.findByText(/2 left out: already added/)).toBeInTheDocument();
  });

  it('keeps an edit made while the import ran, and says the list has moved', async () => {
    let finish!: () => void;
    vi.mocked(importOpml).mockReturnValue(
      new Promise((resolve) => (finish = () => resolve(imported))),
    );
    const pickFile = await mountPage();
    await pickFile();
    await typeTitle('Typed meanwhile');
    finish();
    expect(await screen.findByRole('alert')).toHaveTextContent('your edits are still here');
    expect(titleInput()).toHaveValue('Typed meanwhile');
  });
});
