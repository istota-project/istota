import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { render, cleanup, fireEvent, screen } from '@testing-library/svelte';

/**
 * The server keeps a stored title the save does not mention (ISSUE-1415), so
 * the page has to say when the user emptied one, and only then.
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

const URL = 'https://example.com/feed.xml';

type Feed = { title?: string; poll_interval_minutes?: number };

function stored(feed: Feed) {
  return {
    config: { settings: {}, categories: [], feeds: [{ url: URL, ...feed }] },
    revision: 'rev-1',
    diagnostics: null,
    feed_state: [],
  } as never;
}

beforeEach(() => {
  vi.mocked(putFeedsConfig)
    .mockReset()
    .mockResolvedValue({
      status: 'ok',
      revision: 'rev-2',
      sync: { categories_added: 0, feeds_added: 0, feeds_updated: 1 },
    } as never);
  vi.mocked(getModuleServices).mockResolvedValue({ module_enabled: true, services: [] } as never);
});

async function editAndSave(feed: Feed, label: string, value: string) {
  vi.mocked(getFeedsConfig).mockResolvedValue(stored(feed));
  render(Page);
  await fireEvent.click(await screen.findByRole('button', { name: 'Subscription actions' }));
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
  await fireEvent.input(await screen.findByLabelText(label), { target: { value } });
  await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  await get(headerSave)!.save();
  return vi.mocked(putFeedsConfig).mock.calls[0][0].feeds[0];
}

describe('the title in a saved subscription', () => {
  it('is sent blank when the user emptied it', async () => {
    expect(await editAndSave({ title: 'Mine' }, 'Title', '')).toEqual({ url: URL, title: '' });
  });

  it('is not sent blank again by the next save', async () => {
    await editAndSave({ title: 'Mine' }, 'Title', '');
    expect(get(headerSave)!.dirty).toBe(false);
    const interval = screen.getByLabelText('Default poll interval (minutes)');
    await fireEvent.input(interval, { target: { value: '45' } });
    await get(headerSave)!.save();
    expect(vi.mocked(putFeedsConfig).mock.calls.map((c) => c[0].feeds)).toEqual([
      [{ url: URL, title: '' }],
      [{ url: URL }],
    ]);
  });

  it('is left out of a new subscription without one', async () => {
    vi.mocked(getFeedsConfig).mockResolvedValue(stored({}));
    render(Page);
    await fireEvent.click(await screen.findByRole('button', { name: '+ Add subscription' }));
    const url = 'https://example.com/other.xml';
    await fireEvent.input(await screen.findByLabelText('URL'), { target: { value: url } });
    await fireEvent.click(screen.getByRole('button', { name: 'Add' }));
    await get(headerSave)!.save();
    expect(vi.mocked(putFeedsConfig).mock.calls[0][0].feeds[1]).toEqual({ url });
  });

  it('is left out where the page read none', async () => {
    expect(await editAndSave({}, 'Poll interval (minutes)', '45')).toEqual({
      url: URL,
      poll_interval_minutes: 45,
    });
  });
});

describe('the poll interval in a saved subscription', () => {
  it('goes back to the default when emptied', async () => {
    const feed = { title: 'Mine', poll_interval_minutes: 45 };
    expect(await editAndSave(feed, 'Poll interval (minutes)', '')).toEqual({
      url: URL,
      title: 'Mine',
    });
  });
});
