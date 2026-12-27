import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { selectName } from '$lib/test/select';

/**
 * The Gmail labels on the feeds settings page. They change at once through
 * their own routes, beside a draft with a Save of its own, so what matters is
 * that each side leaves the other alone.
 */

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {
  exportOpmlUrl: vi.fn(() => '/istota/api/feeds/opml'),
});

import { get } from 'svelte/store';

import {
  addFeedSource,
  deleteFeedSource,
  getFeedSources,
  getFeedsConfig,
  getGmailLabels,
  getModuleServices,
  mergeMailFeed,
  putFeedsConfig,
  refreshFeedSource,
  refreshFeeds,
  removeMailFeed,
  restoreMailFeed,
  splitMailFeed,
  updateFeedSource,
  updateMailFeed,
  type MailFeed,
  type FeedSource,
  type GmailAccess,
} from '$lib/api';
import { headerSave } from '@minot/ui/stores/headerSave';
import { clearNotices, notices } from '@minot/ui/stores/notices';
import Page from './+page.svelte';

afterEach(cleanup);

function mailFeed(id: number, title: string, changes: Partial<MailFeed> = {}) {
  return {
    id,
    feed_id: 100 + id,
    title,
    category: 'blogs',
    match_text: '',
    last_post_at: '2026-12-20T08:00:00Z',
    removed: false,
    ...changes,
  };
}

function source(changes: Partial<FeedSource> = {}): FeedSource {
  return {
    id: 1,
    label_id: 'Label_1',
    label: 'Reading',
    category: 'blogs',
    poll_interval_minutes: 15,
    group_by: 'sender',
    skip_auth: true,
    skip_transactional: true,
    last_fetched_at: '2026-12-26T08:00:00Z',
    last_throttled_at: null,
    last_error: null,
    last_error_reason: null,
    error_count: 0,
    skipped: { transactional: 0, auth: 0, unreadable: 0 },
    feeds: [mailFeed(1, 'Alpha Letter'), mailFeed(2, 'Beta Letter')],
    ...changes,
  };
}

const answer = (sources: FeedSource[], access: GmailAccess = 'ok') => ({
  access,
  categories: [
    { slug: 'blogs', title: 'Blogs' },
    { slug: 'news', title: 'News' },
  ],
  sources,
});

beforeEach(() => {
  vi.clearAllMocks();
  clearNotices();
  vi.mocked(getModuleServices).mockResolvedValue({ module_enabled: true, services: [] } as never);
  vi.mocked(getFeedsConfig).mockResolvedValue({
    config: {
      settings: {},
      categories: [{ slug: 'blogs', title: 'Blogs' }],
      feeds: [{ url: 'https://example.com/feed.xml', title: 'Example Blog' }],
    },
    revision: 'rev-1',
    diagnostics: { total_feeds: 1, total_entries: 0, unread_entries: 0, error_feeds: 0 },
    feed_state: [],
  } as never);
  vi.mocked(getFeedSources).mockResolvedValue(answer([source()]));
});

async function mountPage() {
  render(Page);
  await screen.findByRole('heading', { name: 'Gmail labels' });
  await waitFor(() => expect(screen.queryByText('Loading…')).toBeNull());
}

const block = (label = 'Reading') => screen.getByRole('region', { name: label });
const table = (label = 'Reading') => screen.getByRole('table', { name: `Feeds from ${label}` });

async function choose(menu: string, item: string) {
  await fireEvent.keyDown(screen.getByRole('button', { name: `Actions for ${menu}` }), {
    key: 'Enter',
  });
  await fireEvent.click(await screen.findByRole('menuitem', { name: item }));
}

async function pick(label: string, option: string) {
  const dialog = await screen.findByRole('dialog');
  const trigger = await within(dialog).findByRole('button', { name: selectName(label) });
  await fireEvent.keyDown(trigger, { key: 'Enter' });
  const found = await screen.findByRole('option', { name: option });
  await fireEvent.pointerUp(found, { pointerType: 'mouse' });
}

const type = (label: string, value: string) =>
  fireEvent.input(screen.getByLabelText(label), { target: { value } });
const press = (name: string) => fireEvent.click(screen.getByRole('button', { name }));

describe('the labels', () => {
  it('lists each label with its feeds and what was left out', async () => {
    vi.mocked(getFeedSources).mockResolvedValue(
      answer([source({ skipped: { transactional: 2, auth: 1, unreadable: 0 } })]),
    );
    await mountPage();
    expect(block()).toHaveTextContent(
      /Category Blogs\. Checked every 15 minutes\. Last read .* ago\./,
    );
    expect(block()).toHaveTextContent('Left out: 2 receipts and payment notices, 1 sign-in mail.');
    expect(within(table()).getAllByRole('row')).toHaveLength(3);
  });

  it.each([
    [90, '90 minutes'],
    [60, 'hour'],
    [180, '3 hours'],
    [1440, 'day'],
    [10080, '7 days'],
  ])('says %i minutes as every %s', async (minutes, said) => {
    vi.mocked(getFeedSources).mockResolvedValue(
      answer([source({ poll_interval_minutes: minutes })]),
    );
    await mountPage();
    expect(block()).toHaveTextContent(`Checked every ${said}.`);
  });

  it('draws merged feeds as one row, and tells a split one by its text', async () => {
    vi.mocked(getFeedSources).mockResolvedValue(
      answer([
        source({
          feeds: [
            mailFeed(1, 'Alpha Letter', { feed_id: 50 }),
            mailFeed(2, 'Alpha Letter', { feed_id: 50 }),
            mailFeed(3, 'Alpha Letter', { match_text: 'garden edition' }),
          ],
        }),
      ]),
    );
    await mountPage();
    const rows = within(table()).getAllByRole('row').slice(1);
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent('2 feeds, merged');
    expect(rows[1]).toHaveTextContent('Mail that contains “garden edition”');
  });

  it('says when a label is one feed, and how to get it back once removed', async () => {
    const whole = mailFeed(1, 'Reading', { feed_id: null, removed: true });
    vi.mocked(getFeedSources).mockResolvedValue(
      answer([source({ group_by: 'label', feeds: [whole] })]),
    );
    await mountPage();
    expect(block()).toHaveTextContent('One feed for the whole label. Category Blogs.');
    expect(block()).toHaveTextContent('Restore it below to read this label');
  });

  it('shows a problem of the label itself, and not one of access that is over', async () => {
    vi.mocked(getFeedSources).mockResolvedValue(
      answer([
        source({
          last_error: 'No label named Reading in Gmail.',
          last_error_reason: 'label_not_found',
        }),
        source({
          id: 2,
          label: 'Later',
          last_error: 'Google is not connected. Connect it in Settings.',
          last_error_reason: 'not_connected',
        }),
      ]),
    );
    await mountPage();
    expect(block()).toHaveTextContent('No label named Reading in Gmail.');
    expect(block('Later')).not.toHaveTextContent('Google is not connected');
  });

  it('keeps a failed load in the card, with a way to try again', async () => {
    vi.mocked(getFeedSources).mockRejectedValueOnce(new Error('Your feeds could not be read.'));
    await mountPage();
    expect(await screen.findByRole('alert')).toHaveTextContent('Your feeds could not be read.');
    expect(screen.getByRole('button', { name: '+ Add subscription' })).toBeInTheDocument();
    await press('Retry');
    expect(await screen.findByRole('region', { name: 'Reading' })).toBeInTheDocument();
  });

  it.each([
    ['not_connected', 'Connect Google'],
    ['access_not_granted', 'Allow Gmail'],
    ['reconnect_needed', 'Reconnect Google'],
  ] as const)('with %s keeps the labels and offers the connection', async (access, link) => {
    vi.mocked(getFeedSources).mockResolvedValue(answer([source()], access));
    await mountPage();
    expect(screen.getByRole('link', { name: link })).toHaveAttribute(
      'href',
      expect.stringContaining('/settings/connections'),
    );
    expect(screen.queryByRole('button', { name: '+ Add a label' })).toBeNull();
    expect(table()).toBeInTheDocument();
  });

  it('adds a label with the category and the interval picked', async () => {
    vi.mocked(getFeedSources).mockResolvedValue(answer([source()]));
    vi.mocked(getGmailLabels).mockResolvedValue([
      { id: 'Label_1', name: 'Reading' },
      { id: 'Label_2', name: 'Travel' },
    ]);
    vi.mocked(addFeedSource).mockResolvedValue(
      source({
        id: 2,
        label_id: 'Label_2',
        label: 'Travel',
        feeds: [],
        last_fetched_at: null,
      }),
    );
    await mountPage();
    await press('+ Add a label');
    await pick('Gmail label', 'Travel');
    await pick('Make feeds', 'One for the whole label');
    await pick('Category', 'News');
    await type('Check every (minutes)', '60');
    await press('Add');
    await waitFor(() =>
      expect(addFeedSource).toHaveBeenCalledWith('Label_2', {
        category: 'news',
        poll_interval_minutes: 60,
        group_by: 'label',
        skip_auth: true,
        skip_transactional: true,
      }),
    );
    expect(await screen.findByRole('region', { name: 'Travel' })).toHaveTextContent('Not read yet');
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('puts a label that left Gmail beside its field, and an interval out of range too', async () => {
    vi.mocked(getGmailLabels).mockResolvedValue([{ id: 'Label_2', name: 'Travel' }]);
    vi.mocked(addFeedSource).mockRejectedValue(
      Object.assign(new Error('This label is no longer in Gmail. Pick another.'), {
        status: 400,
        body: { code: 'label_not_found' },
      }),
    );
    await mountPage();
    await press('+ Add a label');
    await pick('Gmail label', 'Travel');
    await type('Check every (minutes)', '3');
    await press('Add');
    expect(await screen.findByText(/Use a whole number from 5/)).toBeInTheDocument();
    expect(addFeedSource).not.toHaveBeenCalled();
    await type('Check every (minutes)', '5');
    await press('Add');
    expect(await screen.findByText(/no longer in Gmail/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Add' })).toBeDisabled();
  });

  it('says why Gmail labels could not be read, inside the dialog', async () => {
    vi.mocked(getGmailLabels).mockRejectedValue(new Error('Google needs to be connected again.'));
    await mountPage();
    await press('+ Add a label');
    const dialog = await screen.findByRole('dialog', { name: 'Add a label' });
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(
      'Google needs to be connected again.',
    );
    expect(within(dialog).getByRole('button', { name: 'Add' })).toBeDisabled();
  });

  it('edits a label without asking Gmail', async () => {
    vi.mocked(updateFeedSource).mockResolvedValue(source({ poll_interval_minutes: 30 }));
    await mountPage();
    await choose('the label Reading', 'Edit');
    await type('Check every (minutes)', '30');
    await fireEvent.click(screen.getByLabelText('Skip receipts and payment notices'));
    await fireEvent.click(screen.getByLabelText('Skip sign-in mail'));
    await press('Save');
    await waitFor(() =>
      expect(updateFeedSource).toHaveBeenCalledWith(1, {
        category: 'blogs',
        poll_interval_minutes: 30,
        group_by: 'sender',
        skip_auth: false,
        skip_transactional: false,
      }),
    );
    expect(getGmailLabels).not.toHaveBeenCalled();
    await waitFor(() => expect(block()).toHaveTextContent('Checked every 30 minutes'));
  });

  it('removes a label once confirmed, and says the mail stays', async () => {
    await mountPage();
    await choose('the label Reading', 'Remove');
    const dialog = await screen.findByRole('dialog', { name: 'Remove label' });
    expect(dialog).toHaveTextContent('deleted here with every post');
    expect(dialog).toHaveTextContent('The mail stays in Gmail.');
    expect(deleteFeedSource).not.toHaveBeenCalled();
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(deleteFeedSource).toHaveBeenCalledWith(1));
    expect(await screen.findByText(/No labels added yet/)).toBeInTheDocument();
  });

  it('reports a refresh that failed as a notice', async () => {
    vi.mocked(refreshFeedSource).mockRejectedValue(new Error('The server did not answer.'));
    await mountPage();
    await choose('the label Reading', 'Refresh now');
    await waitFor(() =>
      expect(get(notices).map((n) => n.message)).toEqual(['The server did not answer.']),
    );
  });
});

describe('the feeds of a label', () => {
  it('renames one and moves it to another category', async () => {
    vi.mocked(updateMailFeed).mockResolvedValue(
      source({ feeds: [mailFeed(1, 'Alpha', { category: 'news' })] }),
    );
    await mountPage();
    await choose('Alpha Letter', 'Edit');
    await type('Title', 'Alpha');
    await pick('Category', 'News');
    await press('Save');
    await waitFor(() =>
      expect(updateMailFeed).toHaveBeenCalledWith(1, 1, { title: 'Alpha', category: 'news' }),
    );
    await waitFor(() => expect(table()).toHaveTextContent('News'));
  });

  it('splits one by a text, once the text is long enough', async () => {
    vi.mocked(splitMailFeed).mockResolvedValue(
      source({
        feeds: [
          mailFeed(1, 'Alpha Letter'),
          mailFeed(3, 'Alpha Garden', { match_text: 'garden edition' }),
        ],
      }),
    );
    await mountPage();
    await choose('Alpha Letter', 'Split');
    await type('Text to look for', 'abc');
    await type('Title of the new feed', 'Alpha Garden');
    await press('Split');
    expect(await screen.findByText('Use at least 4 characters.')).toBeInTheDocument();
    expect(splitMailFeed).not.toHaveBeenCalled();
    await type('Text to look for', ' garden edition ');
    await press('Split');
    await waitFor(() =>
      expect(splitMailFeed).toHaveBeenCalledWith(1, 1, {
        match_text: 'garden edition',
        title: 'Alpha Garden',
      }),
    );
    await waitFor(() => expect(table()).toHaveTextContent('Alpha Garden'));
  });

  it('merges one into another of the same label', async () => {
    vi.mocked(mergeMailFeed).mockResolvedValue(
      source({
        feeds: [
          mailFeed(1, 'Beta Letter', { feed_id: 102 }),
          mailFeed(2, 'Beta Letter', { feed_id: 102 }),
        ],
      }),
    );
    await mountPage();
    await choose('Alpha Letter', 'Merge into…');
    expect(screen.getByRole('button', { name: 'Merge' })).toBeDisabled();
    await pick('Merge into', 'Beta Letter');
    await press('Merge');
    await waitFor(() => expect(mergeMailFeed).toHaveBeenCalledWith(1, 1, 2));
    await waitFor(() => expect(within(table()).getAllByRole('row')).toHaveLength(2));
  });

  it('keeps the dialog open with the reason of a refusal', async () => {
    vi.mocked(updateMailFeed).mockRejectedValue(new Error('A title must be shorter.'));
    await mountPage();
    await choose('Alpha Letter', 'Edit');
    await press('Save');
    const dialog = screen.getByRole('dialog', { name: 'Edit feed' });
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('A title must be shorter.');
  });

  it('removes one once confirmed, and restores it from the Removed list', async () => {
    const gone = mailFeed(1, 'Alpha Letter', { feed_id: null, removed: true });
    vi.mocked(removeMailFeed).mockResolvedValue(
      source({ feeds: [gone, mailFeed(2, 'Beta Letter')] }),
    );
    vi.mocked(restoreMailFeed).mockResolvedValue(source());
    await mountPage();
    await choose('Alpha Letter', 'Remove');
    const dialog = await screen.findByRole('dialog', { name: 'Remove feed' });
    expect(dialog).toHaveTextContent('It still arrives in Gmail.');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(removeMailFeed).toHaveBeenCalledWith(1, 1));

    expect(await screen.findByText('Removed (1)')).toBeInTheDocument();
    expect(within(table()).queryByText('Alpha Letter')).toBeNull();
    // Inside a closed <details>, which the disclosure's own tests open.
    await fireEvent.click(
      screen.getByRole('button', { name: 'Restore Alpha Letter', hidden: true }),
    );
    await waitFor(() => expect(restoreMailFeed).toHaveBeenCalledWith(1, 1));
    await waitFor(() => expect(within(table()).getByText('Alpha Letter')).toBeInTheDocument());
    expect(screen.queryByText(/^Removed/)).toBeNull();
  });

  it('does not split a row merged from two senders', async () => {
    vi.mocked(getFeedSources).mockResolvedValue(
      answer([
        source({
          feeds: [
            mailFeed(1, 'Alpha Letter', { feed_id: 50 }),
            mailFeed(2, 'Alpha Letter', { feed_id: 50 }),
          ],
        }),
      ]),
    );
    await mountPage();
    await fireEvent.keyDown(screen.getByRole('button', { name: 'Actions for Alpha Letter' }), {
      key: 'Enter',
    });
    expect(await screen.findByRole('menuitem', { name: 'Split' })).toHaveAttribute('data-disabled');
  });
});

describe('beside the page’s own draft', () => {
  const rename = (value: string) =>
    fireEvent.input(screen.getByLabelText('Title for blogs'), { target: { value } });

  it('neither dirties nor loses the draft', async () => {
    vi.mocked(removeMailFeed).mockResolvedValue(source({ feeds: [mailFeed(2, 'Beta Letter')] }));
    await mountPage();
    await rename('Mine');
    await choose('Alpha Letter', 'Remove');
    const dialog = await screen.findByRole('dialog', { name: 'Remove feed' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(within(table()).queryByText('Alpha Letter')).toBeNull());
    expect(screen.getByLabelText('Title for blogs')).toHaveValue('Mine');
    expect(get(headerSave)!.dirty).toBe(true);
    expect(getFeedsConfig).toHaveBeenCalledOnce();

    await rename('Blogs');
    expect(get(headerSave)!.dirty).toBe(false);
  });

  it('reads the labels again after a save, which can change the categories', async () => {
    vi.mocked(putFeedsConfig).mockResolvedValue({
      status: 'ok',
      revision: 'rev-2',
      sync: { categories_added: 0, feeds_added: 0, feeds_updated: 0 },
    });
    await mountPage();
    await rename('Mine');
    await get(headerSave)!.save();
    await waitFor(() => expect(getFeedSources).toHaveBeenCalledTimes(2));
  });

  it('counts the labels in Refresh all now', async () => {
    vi.mocked(refreshFeeds).mockResolvedValue({
      status: 'queued',
      feeds_queued: 1,
      sources_queued: 2,
    });
    await mountPage();
    await press('Refresh all now');
    expect(await screen.findByText(/Queued 1 feed and 2 Gmail labels/)).toBeInTheDocument();
  });

  it('sends a gmail: address typed as a subscription here', async () => {
    await mountPage();
    await press('+ Add subscription');
    await type('URL', 'gmail:Reading');
    await press('Add');
    const dialog = screen.getByRole('dialog', { name: 'Add subscription' });
    expect(within(dialog).getByText(/on the Gmail labels card/)).toBeInTheDocument();
    await type('URL', 'https://example.com/other.xml');
    await press('Add');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });
});
