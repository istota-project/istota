import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { render, cleanup, fireEvent, screen, waitFor } from '@testing-library/svelte';

/**
 * A save from a page that is behind the stored list (ISSUE-1401). The save
 * replaces the list, so the server refuses it; what is asserted here is that
 * the page sends the revision it read, keeps the edits on a refusal, and never
 * takes a newer revision than the list it holds.
 */

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {
  exportOpmlUrl: vi.fn(() => '/istota/api/feeds/opml'),
});

import { get } from 'svelte/store';

import { getFeedsConfig, getModuleServices, putFeedsConfig } from '$lib/api';
import { headerSave } from '@minot/ui/stores/headerSave';
import Page from './+page.svelte';

afterEach(cleanup);

function stored(revision: string, title = 'Blogs') {
  return {
    config: { settings: {}, categories: [{ slug: 'blogs', title }], feeds: [] },
    revision,
    diagnostics: null,
    feed_state: [],
  } as never;
}

const refused = () =>
  Object.assign(new Error('Your subscriptions changed'), {
    status: 409,
    body: { error: 'Your subscriptions changed', code: 'conflict' },
  });

beforeEach(() => {
  vi.mocked(putFeedsConfig).mockReset();
  vi.mocked(getFeedsConfig).mockReset().mockResolvedValue(stored('rev-1'));
  vi.mocked(getModuleServices).mockResolvedValue({ module_enabled: true, services: [] } as never);
});

const saved = (revision: string) =>
  ({
    status: 'ok',
    revision,
    sync: { categories_added: 0, feeds_added: 0, feeds_updated: 0 },
  }) as never;

const titleInput = () => screen.getByLabelText('Title for blogs');
const typeTitle = (value: string) => fireEvent.input(titleInput(), { target: { value } });

async function mountPage() {
  render(Page);
  await screen.findByRole('button', { name: '+ Add category' });
}

async function saveViaHeader() {
  await get(headerSave)!.save();
}

describe('a save from a page behind the stored list', () => {
  it('sends the revision it read, then the one the save returned', async () => {
    await mountPage();
    vi.mocked(putFeedsConfig).mockResolvedValue(saved('rev-2'));
    // Something else added a feed between the save and the read after it.
    vi.mocked(getFeedsConfig).mockResolvedValue(stored('rev-3'));

    await typeTitle('First');
    await saveViaHeader();
    await typeTitle('Second');
    await saveViaHeader();

    expect(vi.mocked(putFeedsConfig).mock.calls.map((c) => c[1])).toEqual(['rev-1', 'rev-2']);
  });

  it('keeps the edits, says why, and reloads only when asked', async () => {
    await mountPage();
    vi.mocked(putFeedsConfig).mockRejectedValue(refused());
    vi.mocked(getFeedsConfig).mockResolvedValue(stored('rev-2', 'Theirs'));

    await typeTitle('Mine');
    await saveViaHeader();

    expect(await screen.findByRole('alert')).toHaveTextContent('Nothing on this page was saved');
    expect(titleInput()).toHaveValue('Mine');
    // Save is in the app bar, so the page may be scrolled far below the alert.
    expect(screen.getByRole('alert').parentElement).toHaveFocus();
    expect(get(headerSave)!.dirty).toBe(true);

    await fireEvent.click(screen.getByRole('button', { name: 'Discard mine and reload' }));
    await waitFor(() => expect(titleInput()).toHaveValue('Theirs'));
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('keeps an edit made while the save was running as unsaved', async () => {
    await mountPage();
    let finish!: () => void;
    vi.mocked(putFeedsConfig).mockReturnValue(
      new Promise((resolve) => (finish = () => resolve(saved('rev-2')))) as never,
    );

    await typeTitle('Sent');
    const saving = saveViaHeader();
    await typeTitle('Later');
    finish();
    await saving;

    expect(titleInput()).toHaveValue('Later');
    expect(get(headerSave)!.dirty).toBe(true);
  });
});
