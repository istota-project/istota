import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { selectName } from '$lib/test/select';

/**
 * The Mail card on the feeds settings page: Gmail labels, addresses of Istota's
 * and folders of connected mail accounts. They change at once through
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
  addFeedAddress,
  addFeedAddressSource,
  addFeedFolderSource,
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
  revokeFeedAddress,
  splitMailFeed,
  updateFeedSource,
  updateMailFeed,
  type MailFeed,
  type FeedAddress,
  type FeedSource,
  type FeedSourcesResponse,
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
    kind: 'gmail',
    label_id: 'Label_1',
    label: 'Reading',
    account: null,
    folder: null,
    addresses: [],
    held: 0,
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

function address(id: number, changes: Partial<FeedAddress> = {}): FeedAddress {
  return {
    id,
    address: `inbox${id}@bot.example.com`,
    status: 'live',
    last_received_at: null,
    held: 0,
    ...changes,
  };
}

const addressSource = (addresses: FeedAddress[], changes: Partial<FeedSource> = {}) =>
  source({
    kind: 'alias',
    label_id: null,
    label: 'Letters',
    addresses,
    held: addresses.reduce((sum, a) => sum + a.held, 0),
    last_fetched_at: null,
    feeds: [],
    ...changes,
  });

const WORK = { id: 5, label: 'Work', address: 'alice@example.com' };
const account = (changes = {}) => ({
  ...WORK,
  default_folder: 'INBOX',
  available: true,
  reason: '',
  ...changes,
});
const folderSource = (changes: Partial<FeedSource> = {}) =>
  source({
    kind: 'imap',
    label_id: null,
    label: 'INBOX/Letters',
    folder: 'INBOX/Letters',
    account: WORK,
    ...changes,
  });

const answer = (
  sources: FeedSource[],
  changes: Partial<FeedSourcesResponse> = {},
): FeedSourcesResponse => ({
  access: 'ok',
  aliases: 'ok',
  folders: 'ok',
  mail_accounts: [],
  categories: [
    { slug: 'blogs', title: 'Blogs' },
    { slug: 'news', title: 'News' },
  ],
  sources,
  ...changes,
});
const show = (...args: Parameters<typeof answer>) =>
  vi.mocked(getFeedSources).mockResolvedValue(answer(...args));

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
  await screen.findByRole('heading', { name: 'Mail' });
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

async function add(kind: string) {
  await fireEvent.keyDown(screen.getByRole('button', { name: '+ Add mail' }), { key: 'Enter' });
  await fireEvent.click(await screen.findByRole('menuitem', { name: kind }));
}

/** The facts of a block, by what each one is called. */
function facts(label = 'Reading') {
  const found: Record<string, string> = {};
  for (const term of block(label).querySelectorAll('dt'))
    found[term.textContent!] = term.nextElementSibling!.textContent!.trim();
  return found;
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
    expect(facts()).toEqual({
      Feeds: 'One per sender',
      Category: 'Blogs',
      Checked: 'Every 15 minutes',
      'Last read': expect.stringMatching(/ago$/),
      'Left out': '2 receipts, 1 sign-in mail',
    });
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
    expect(facts().Checked).toBe(`Every ${said}`);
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
    expect(facts().Feeds).toBe('One for the label');
    expect(block()).toHaveTextContent('Restore it below to read the mail of this label again');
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
    vi.mocked(getFeedSources).mockResolvedValue(answer([source()], { access }));
    await mountPage();
    expect(screen.getByRole('link', { name: link })).toHaveAttribute(
      'href',
      expect.stringContaining('/settings/connections'),
    );
    expect(table()).toBeInTheDocument();
    await fireEvent.keyDown(screen.getByRole('button', { name: '+ Add mail' }), { key: 'Enter' });
    expect(await screen.findByRole('menuitem', { name: `Gmail label: ${link}` })).toHaveAttribute(
      'href',
      expect.stringContaining('/settings/connections'),
    );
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
    await add('Gmail label');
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
    expect(await screen.findByRole('region', { name: 'Travel' })).toHaveTextContent('Not yet');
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
    await add('Gmail label');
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
    await add('Gmail label');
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
    await waitFor(() => expect(facts().Checked).toBe('Every 30 minutes'));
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
    expect(await screen.findByRole('list', { name: 'Ways to add mail' })).toBeInTheDocument();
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

describe('the addresses', () => {
  it('are no business of Google: an address alone shows no Gmail warning', async () => {
    show([addressSource([address(1)])], { access: 'not_connected' });
    await mountPage();
    expect(block('Letters')).toHaveTextContent('Give this address out where you want to subscribe');
    expect(facts('Letters')).toEqual({ Feeds: 'One per sender', Category: 'Blogs' });
    expect(screen.queryByText(/Google/)).toBeNull();
    expect(screen.queryByRole('region', { name: 'Gmail labels' })).toBeNull();
  });

  it('is made under a name, and offered to copy at once', async () => {
    show([source()]);
    vi.mocked(addFeedAddressSource).mockResolvedValue(addressSource([address(1)], { id: 9 }));
    await mountPage();
    await add('Email address');
    expect(screen.getByRole('button', { name: 'Add' })).toBeDisabled();
    expect(screen.queryByLabelText('Check every (minutes)')).toBeNull();
    await type('Name', ' Letters ');
    await fireEvent.click(screen.getByLabelText('Hold receipts and payment notices'));
    await press('Add');
    const dialog = await screen.findByRole('dialog', { name: 'Your new address' });
    expect(addFeedAddressSource).toHaveBeenCalledWith({
      name: 'Letters',
      category: null,
      group_by: 'sender',
      skip_auth: true,
      skip_transactional: false,
    });
    expect(within(dialog).getByDisplayValue('inbox1@bot.example.com')).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Copy Address' })).toBeInTheDocument();
  });

  it('puts a refused name beside its field, and any other refusal in the dialog', async () => {
    show([source()]);
    vi.mocked(addFeedAddressSource)
      .mockRejectedValueOnce(
        Object.assign(new Error('Give a name.'), { body: { field: 'name' }, status: 400 }),
      )
      .mockRejectedValueOnce(
        Object.assign(new Error('You have too many.'), { body: { code: 'limit' }, status: 409 }),
      );
    await mountPage();
    await add('Email address');
    await type('Name', 'Letters');
    await press('Add');
    await waitFor(() =>
      expect(screen.getByLabelText('Name')).toHaveAccessibleDescription(/Give a name/),
    );
    await press('Add');
    const dialog = screen.getByRole('dialog', { name: 'Add an address' });
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('You have too many.');
  });

  it('is renamed', async () => {
    show([addressSource([address(1)])]);
    vi.mocked(updateFeedSource).mockResolvedValue(addressSource([address(1)], { label: 'Poems' }));
    await mountPage();
    await choose('the address Letters', 'Edit');
    await type('Name', 'Poems');
    await press('Save');
    expect(await screen.findByRole('region', { name: 'Poems' })).toBeInTheDocument();
    expect(updateFeedSource).toHaveBeenCalledWith(1, {
      name: 'Poems',
      category: 'blogs',
      group_by: 'sender',
      skip_auth: true,
      skip_transactional: true,
    });
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('is replaced: a second one is made, then the old one is turned off', async () => {
    const old = address(1, { last_received_at: '2026-12-26T08:00:00Z' });
    show([addressSource([old])]);
    vi.mocked(addFeedAddress).mockResolvedValue(addressSource([address(2), old]));
    vi.mocked(revokeFeedAddress).mockResolvedValue(
      addressSource([address(2), { ...old, status: 'revoked' }]),
    );
    await mountPage();
    expect(screen.queryByRole('button', { name: 'Actions for inbox1@bot.example.com' })).toBeNull();
    await choose('the address Letters', 'New address');
    const dialog = await screen.findByRole('dialog', { name: 'Your new address' });
    expect(within(dialog).getByDisplayValue('inbox2@bot.example.com')).toBeInTheDocument();
    expect(dialog).toHaveTextContent('then turn the old one off');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Done' }));
    await choose('inbox1@bot.example.com', 'Turn off');
    const confirm = await screen.findByRole('dialog', { name: 'Turn off address' });
    expect(confirm).toHaveTextContent('inbox1@bot.example.com');
    expect(revokeFeedAddress).not.toHaveBeenCalled();
    await fireEvent.click(within(confirm).getByRole('button', { name: 'Turn off' }));
    await waitFor(() => expect(revokeFeedAddress).toHaveBeenCalledWith(1, 1));
    expect(await screen.findByText('Turned off (1)')).toBeInTheDocument();
    const live = screen.getByRole('list', { name: 'Addresses of Letters' });
    expect(within(live).getAllByRole('listitem')).toHaveLength(1);
  });

  it('links its held mail to the Aliases card', async () => {
    show([addressSource([address(3), address(2, { held: 1 })])]);
    await mountPage();
    const href = expect.stringMatching(/\/settings\/email\?alias=2$/);
    expect(
      screen.getByRole('link', { name: '1 held mail for inbox2@bot.example.com' }),
    ).toHaveAttribute('href', href);
    expect(screen.getByRole('link', { name: 'Open held mail' })).toHaveAttribute('href', href);
  });

  it('says it when none takes mail any more, and makes another', async () => {
    const off = address(1, { status: 'revoked' });
    show([addressSource([off])]);
    vi.mocked(addFeedAddress).mockRejectedValue(new Error('You have too many.'));
    await mountPage();
    expect(block('Letters')).toHaveTextContent('Every address is turned off');
    expect(block('Letters')).not.toHaveTextContent('Give this address out');
    await press('Make an address');
    await waitFor(() => expect(get(notices).map((n) => n.message)).toEqual(['You have too many.']));
  });

  it('with catch-all mode off keeps what is there, without links that lead nowhere', async () => {
    show([addressSource([address(1, { held: 2 })], { feeds: [mailFeed(1, 'Alpha Letter')] })], {
      aliases: 'catchall_off',
    });
    await mountPage();
    const group = screen.getByRole('region', { name: 'Addresses' });
    expect(group).toHaveTextContent('Addresses for mail are turned off on this server.');
    expect(group).toHaveTextContent('2 held mails');
    expect(within(group).queryByRole('link')).toBeNull();
    expect(table('Letters')).toBeInTheDocument();
    await fireEvent.keyDown(screen.getByRole('button', { name: '+ Add mail' }), { key: 'Enter' });
    expect(await screen.findByRole('menuitem', { name: /^Email address/ })).toHaveAttribute(
      'data-disabled',
    );
  });

  it('says what becomes of its mail when it is removed', async () => {
    show([addressSource([address(1)])]);
    await mountPage();
    await choose('the address Letters', 'Remove');
    expect(await screen.findByRole('dialog', { name: 'Remove address' })).toHaveTextContent(
      'mail to them is thrown away',
    );
  });
});

describe('the folders', () => {
  it('adds one of the only account that can be read', async () => {
    const bare = account({ id: 6, label: 'Old', available: false, reason: 'No password.' });
    show([source()], { mail_accounts: [account(), bare] });
    vi.mocked(addFeedFolderSource).mockResolvedValue(folderSource({ id: 2 }));
    await mountPage();
    await add('Mail account folder');
    expect(screen.getByRole('button', { name: selectName('Mail account') })).toHaveTextContent(
      'Work',
    );
    expect(screen.getByLabelText('Folder')).toHaveValue('INBOX');
    await type('Folder', ' INBOX/Letters ');
    await press('Add');
    await waitFor(() =>
      expect(addFeedFolderSource).toHaveBeenCalledWith(5, 'INBOX/Letters', {
        category: null,
        poll_interval_minutes: 15,
        group_by: 'sender',
        skip_auth: true,
        skip_transactional: true,
      }),
    );
    await screen.findByRole('region', { name: 'INBOX/Letters' });
    expect(facts('INBOX/Letters').Account).toBe('Work');
  });

  it('goes to the folder of the account picked, and keeps one that was typed', async () => {
    const other = account({ id: 6, label: 'Club', default_folder: 'Lists' });
    show([source()], { mail_accounts: [account(), other] });
    vi.mocked(addFeedFolderSource).mockRejectedValue(
      Object.assign(new Error('That is no folder name.'), { body: { field: 'folder' } }),
    );
    await mountPage();
    await add('Mail account folder');
    await pick('Mail account', 'Club');
    expect(screen.getByLabelText('Folder')).toHaveValue('Lists');
    await type('Folder', 'Mine');
    await pick('Mail account', 'Work');
    expect(screen.getByLabelText('Folder')).toHaveValue('Mine');
    await press('Add');
    await waitFor(() =>
      expect(screen.getByLabelText('Folder')).toHaveAccessibleDescription(/That is no folder name/),
    );
  });

  it.each<[string, Partial<FeedSource>, Partial<FeedSourcesResponse>, RegExp, boolean]>([
    ['account gone', { account: null }, {}, /mail account of this folder was removed/, false],
    ['account turned off', {}, { mail_accounts: [] }, /This mail account is turned off/, true],
    [
      'password missing',
      {},
      { mail_accounts: [account({ available: false, reason: 'The password is missing.' })] },
      /The password is missing/,
      true,
    ],
    [
      'folder not found',
      { last_error: 'No folder named X.', last_error_reason: 'folder_not_found' },
      { mail_accounts: [account()] },
      /No folder named X\. If it was renamed/,
      false,
    ],
  ])('says what is wrong: %s', async (_, changes, page, said, linked) => {
    show([folderSource(changes)], page);
    await mountPage();
    expect(block('INBOX/Letters')).toHaveTextContent(said);
    const link = within(block('INBOX/Letters')).queryByRole('link', { name: 'Mail accounts' });
    expect(!!link).toBe(linked);
    if (link) expect(link).toHaveAttribute('href', expect.stringMatching(/\/settings\/email$/));
  });

  it('leaves out a problem of the account that is over', async () => {
    show([folderSource({ last_error: 'Old news.', last_error_reason: 'password_missing' })], {
      mail_accounts: [account()],
    });
    await mountPage();
    expect(block('INBOX/Letters')).not.toHaveTextContent('Old news.');
  });

  it('says once that mail accounts are turned off on the server', async () => {
    const off = account({ available: false, reason: 'Turned off on this server.' });
    show([folderSource(), folderSource({ id: 2, label: 'Notices' })], {
      folders: 'mail_accounts_disabled',
      mail_accounts: [off],
    });
    await mountPage();
    expect(screen.getAllByText(/turned off on this server/i)).toHaveLength(1);
  });
});

describe('with nothing added', () => {
  const way = (name: string) =>
    within(screen.getByRole('heading', { name }).closest('li') as HTMLElement);

  it('offers each way there is', async () => {
    show([], { mail_accounts: [account()] });
    await mountPage();
    for (const kind of ['Gmail label', 'Email address', 'Mail account folder'])
      expect(screen.getByRole('button', { name: `Add: ${kind}` })).toBeInTheDocument();
    await press('Add: Email address');
    expect(await screen.findByRole('dialog', { name: 'Add an address' })).toBeInTheDocument();
  });

  it('says what each one lacks and where that is set up', async () => {
    show([], { access: 'not_connected', aliases: 'catchall_off' });
    await mountPage();
    expect(screen.queryByRole('button', { name: /^Add:/ })).toBeNull();
    expect(way('Gmail label').getByRole('link', { name: 'Connect Google' })).toHaveAttribute(
      'href',
      expect.stringContaining('/settings/connections'),
    );
    expect(way('Email address').getByText(/An administrator can turn them on/)).toBeInTheDocument();
    expect(
      way('Mail account folder').getByRole('link', { name: 'Connect an account' }),
    ).toHaveAttribute('href', expect.stringContaining('/settings/email'));
  });

  it('does not send a user to connect an account the server would refuse', async () => {
    show([], { folders: 'mail_accounts_disabled' });
    await mountPage();
    expect(way('Mail account folder').getByText(/turned off on this server/)).toBeInTheDocument();
    expect(way('Mail account folder').queryByRole('link')).toBeNull();
  });
});

describe('the feeds of a source', () => {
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

  it('reads the sources again after a save, which can change the categories', async () => {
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

  it('counts the mail sources in Refresh all now', async () => {
    vi.mocked(refreshFeeds).mockResolvedValue({
      status: 'queued',
      feeds_queued: 1,
      sources_queued: 2,
    });
    await mountPage();
    await press('Refresh all now');
    expect(await screen.findByText(/Queued 1 feed and 2 mail sources/)).toBeInTheDocument();
  });

  it.each(['gmail:Reading', 'alias:Letters', 'IMAP:5/Lists', 'mail-feed:3'])(
    'sends %s typed as a subscription here',
    async (typed) => {
      await mountPage();
      await press('+ Add subscription');
      await type('URL', typed);
      await press('Add');
      const dialog = screen.getByRole('dialog', { name: 'Add subscription' });
      expect(within(dialog).getByText(/on the Mail card/)).toBeInTheDocument();
      await type('URL', 'https://example.com/other.xml');
      await press('Add');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    },
  );
});
