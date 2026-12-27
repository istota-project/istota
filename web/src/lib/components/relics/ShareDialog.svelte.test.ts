/**
 * The Relics view's Share: the choices with their defaults, who is picked, that
 * what is shared is the version the dialog was opened on or the one others have,
 * and what it says of a share there is.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { Relic, RelicReader, RelicShareState } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

import ShareDialog from './ShareDialog.svelte';

const ADDRESS = 'https://istota.example.invalid/r/tok';
const relic = {
  id: '0123456789abcdef',
  title: 'Trip plan',
  address: '/istota/relics/0123456789abcdef/',
} as Relic;

const PAGE = 'https://istota.example.invalid/istota/relics/0123456789abcdef/';
const NOT_SHARED: RelicShareState = {
  digest: 'd1',
  share: null,
  page_address: PAGE,
  options: {
    users: [
      { id: 'bob', label: 'Bob' },
      { id: 'carol', label: 'Carol' },
    ],
    groups: [{ id: 'family', label: 'Family' }],
  },
  this_computer_only: false,
};
const NOBODY = { users: [], groups: [] };

const reader = (
  id: string,
  kind: RelicReader['kind'] = 'user',
  state: RelicReader['state'] = 'ok',
): RelicReader => ({ kind, id, label: id[0].toUpperCase() + id.slice(1), state });

/** A share by link alone, unless told more. */
function shared(more: object = {}): RelicShareState {
  return {
    ...NOT_SHARED,
    share: {
      follows: false,
      older: false,
      missing: false,
      expires_at: '2027-01-26T10:00:00Z',
      shared_at: '2026-12-27T10:00:00Z',
      digest: 'd1',
      by_link: true,
      together: false,
      readers: [],
      address: ADDRESS,
      ...more,
    },
  };
}

function mount() {
  const props = {
    open: true,
    relic,
    botName: 'Octo',
    onChanged: vi.fn(),
    onStop: vi.fn(),
    onAuthLost: vi.fn(),
  };
  return { ...render(ShareDialog, { props }), props };
}

const shareButton = () => screen.findByRole('button', { name: 'Share' });
const entriesChoice = () => screen.queryByRole('radiogroup', { name: 'What is saved in it' });
const NOT_SHARED_BY_LINK = /What you saved in the page is not shared/;
const linkBox = () => screen.getByRole('checkbox', { name: 'Anyone with the link' });
const sent = () => api.shareRelic.mock.calls.at(-1)?.[1];
/** What every press sends, unless told otherwise. */
const choices = (more: object = {}) => ({
  digest: 'd1',
  version: 'this',
  days: 30,
  link: true,
  users: [],
  groups: [],
  entries: 'apart',
  ...more,
});

async function pick(name: string) {
  await fireEvent.click(screen.getByRole('combobox', { name: 'People and groups' }));
  const option = await screen.findByRole('option', { name });
  await fireEvent.pointerUp(option, { pointerType: 'mouse', button: 0 });
  await screen.findByRole('button', { name: `Remove ${name}` });
}

const choice = (name: RegExp | string) => screen.getByRole('radio', { name });
const refusal = (status: number, message = 'refused') =>
  Object.assign(new Error(message), { status });

beforeEach(() => {
  api.relicSourceAddress.mockImplementation((id: string) => `/istota/api/relics/${id}/source`);
  api.getRelicShare.mockResolvedValue(NOT_SHARED);
  api.shareRelic.mockResolvedValue(shared());
});

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe('a relic that is not shared', () => {
  it('shares nothing on open, and offers a look', async () => {
    mount();
    await shareButton();
    expect(linkBox()).not.toBeChecked();
    expect(screen.queryByRole('button', { name: /^Remove / })).toBeNull();
    for (const [name, address] of [
      ['Open the page', relic.address],
      ['View source', '/istota/api/relics/0123456789abcdef/source'],
    ]) {
      const link = screen.getByRole('link', { name });
      expect(link).toHaveAttribute('href', address);
      expect(link).toHaveAttribute('target', '_blank');
      expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    }
    expect(choice(/^This version/)).toBeChecked();
    expect(choice('30 days')).toBeChecked();
    // Said before it is chosen, not after.
    expect(
      screen.getByText('Whatever Octo saves here later is visible to everyone who can open it.'),
    ).toBeInTheDocument();
    expect(api.shareRelic).not.toHaveBeenCalled();
  });

  it('shares the version it was opened on, as was chosen, and shows the link', async () => {
    const { props } = mount();
    await shareButton();
    await fireEvent.click(linkBox());
    await fireEvent.click(await shareButton());
    await waitFor(() => expect(screen.getByDisplayValue(ADDRESS)).toBeInTheDocument());
    expect(api.shareRelic).toHaveBeenCalledExactlyOnceWith(relic.id, choices());
    expect(screen.getByRole('button', { name: 'Copy Link' })).toBeInTheDocument();
    expect(screen.queryByDisplayValue(PAGE)).toBeNull();
    expect(props.onChanged).toHaveBeenCalled();
  });

  it('is shared with nobody until somebody is picked', async () => {
    mount();
    expect(await shareButton()).toBeDisabled();
    await pick('Bob');
    expect(await shareButton()).toBeEnabled();
    await fireEvent.click(screen.getByRole('button', { name: 'Remove Bob' }));
    expect(await shareButton()).toBeDisabled();
    await fireEvent.click(linkBox());
    expect(await shareButton()).toBeEnabled();
  });

  it('goes to the people and groups that were picked, with no link', async () => {
    api.shareRelic.mockResolvedValue(
      shared({
        by_link: false,
        address: null,
        readers: [reader('carol'), reader('family', 'group')],
      }),
    );
    mount();
    await shareButton();
    await pick('Carol');
    expect(screen.queryByText(/join the group later/)).toBeNull();
    await pick('Family (group)');
    expect(
      screen.getByText('People who join the group later can open it too.'),
    ).toBeInTheDocument();
    await fireEvent.click(await shareButton());
    // Where they open it, which needs no link of its own.
    expect(await screen.findByDisplayValue(PAGE)).toBeInTheDocument();
    expect(sent()).toEqual(choices({ link: false, users: ['carol'], groups: ['family'] }));
    expect(screen.getByText('Family (group)')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Copy Link' })).toBeNull();
    expect(screen.queryByText(/cannot be shown again/)).toBeNull();
  });

  it('asks what becomes of the entries once somebody is picked, and shares none unless told', async () => {
    mount();
    await shareButton();
    expect(entriesChoice()).toBeNull();
    expect(screen.queryByText(NOT_SHARED_BY_LINK)).toBeNull();
    // A link never gets them, so there is nothing to choose.
    await fireEvent.click(linkBox());
    expect(entriesChoice()).toBeNull();
    expect(screen.getByText(NOT_SHARED_BY_LINK)).toBeInTheDocument();

    await pick('Bob');
    expect(screen.queryByText(NOT_SHARED_BY_LINK)).toBeNull();
    // Between who can open it and which version they get.
    const order = ['People and groups', 'What is saved in it', 'What is shared'].map((label) =>
      screen.getByText(label, { selector: '.field-label' }),
    );
    for (const [i, label] of order.slice(1).entries())
      expect(order[i].compareDocumentPosition(label)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(choice(/^Kept apart/)).toBeChecked();
    expect(choice(/^Kept apart/)).toHaveTextContent(
      'Each person has their own entries. Yours are not shared.',
    );
    expect(choice(/^Used together/)).toHaveTextContent(
      'Everyone you picked sees and changes the same entries, also those you made already.',
    );
    await fireEvent.click(await shareButton());
    expect(sent()).toEqual(choices({ users: ['bob'] }));
  });

  it('shares its entries with whom was picked, when that was chosen', async () => {
    api.shareRelic.mockResolvedValue(shared({ together: true, readers: [reader('bob')] }));
    mount();
    await shareButton();
    await pick('Bob');
    await fireEvent.click(choice(/^Used together/));
    await fireEvent.click(await shareButton());
    expect(sent()).toEqual(choices({ link: false, users: ['bob'], entries: 'together' }));
    expect(await screen.findByText(/sees and changes the same entries/)).toBeInTheDocument();
  });

  it('keeps them apart again once nobody is picked, whoever is picked next', async () => {
    mount();
    await shareButton();
    await pick('Bob');
    await fireEvent.click(choice(/^Used together/));
    await fireEvent.click(screen.getByRole('button', { name: 'Remove Bob' }));
    expect(entriesChoice()).toBeNull();
    await pick('Carol');
    expect(choice(/^Kept apart/)).toBeChecked();
    await fireEvent.click(await shareButton());
    expect(sent().entries).toBe('apart');
  });

  it('keeps them apart when the one picked is no longer on offer', async () => {
    api.shareRelic.mockRejectedValueOnce(refusal(409, 'Look at the list again.'));
    mount();
    await shareButton();
    await fireEvent.click(linkBox());
    await pick('Bob');
    await fireEvent.click(choice(/^Used together/));
    api.getRelicShare.mockResolvedValue({
      ...NOT_SHARED,
      options: { users: [{ id: 'carol', label: 'Carol' }], groups: [] },
    });
    await fireEvent.click(await shareButton());
    await waitFor(() => expect(entriesChoice()).toBeNull());
    await fireEvent.click(await shareButton());
    expect(sent()).toEqual(choices());
  });

  it('has only the link to share by where there is nobody else', async () => {
    api.getRelicShare.mockResolvedValue({ ...NOT_SHARED, options: NOBODY });
    mount();
    await shareButton();
    expect(screen.getByText(/Anyone with the link can open it/)).toBeInTheDocument();
    expect(screen.queryByRole('combobox')).toBeNull();
    expect(screen.queryByRole('checkbox')).toBeNull();
    await fireEvent.click(await shareButton());
    expect(sent()).toEqual(choices());
  });

  it('tells two of one name apart', async () => {
    api.getRelicShare.mockResolvedValue({
      ...NOT_SHARED,
      options: {
        users: [
          { id: 'bob', label: 'Bob' },
          { id: 'robert', label: 'Bob' },
        ],
        groups: [],
      },
    });
    mount();
    await shareButton();
    await pick('Bob, robert');
    await fireEvent.click(await shareButton());
    expect(sent().users).toEqual(['robert']);
  });

  it('takes later versions and no end only when they were chosen', async () => {
    mount();
    await shareButton();
    await fireEvent.click(choice(/^This and later versions/));
    await fireEvent.click(choice('Until I stop it'));
    await fireEvent.click(linkBox());
    await fireEvent.click(await shareButton());
    expect(api.shareRelic).toHaveBeenCalledExactlyOnceWith(
      relic.id,
      choices({ version: 'later', days: null }),
    );
  });

  it('that was saved again is not shared unseen, and the next press is for the new version', async () => {
    api.shareRelic.mockRejectedValueOnce(refusal(409, 'Look at it again, then share it.'));
    mount();
    await shareButton();
    await pick('Bob');
    await fireEvent.click(linkBox());
    api.getRelicShare.mockResolvedValue({ ...NOT_SHARED, digest: 'd2' });
    await fireEvent.click(await shareButton());
    expect(await screen.findByRole('alert')).toHaveTextContent('Look at it again, then share it.');
    expect(api.shareRelic).toHaveBeenCalledTimes(1);
    expect(screen.queryByDisplayValue(ADDRESS)).toBeNull();
    await fireEvent.click(await shareButton());
    expect(sent()).toEqual(choices({ digest: 'd2', users: ['bob'] }));
  });

  it('drops somebody who is no longer on offer, and says so', async () => {
    api.shareRelic.mockRejectedValueOnce(refusal(409, 'Look at the list again.'));
    mount();
    await shareButton();
    await pick('Bob');
    await pick('Carol');
    api.getRelicShare.mockResolvedValue({
      ...NOT_SHARED,
      options: { users: [{ id: 'carol', label: 'Carol' }], groups: [] },
    });
    await fireEvent.click(await shareButton());
    expect(await screen.findByRole('alert')).toHaveTextContent('Look at the list again.');
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Remove Bob' })).toBeNull());
    await fireEvent.click(await shareButton());
    expect(sent().users).toEqual(['carol']);
  });

  it('starts from the defaults each time it opens, whatever was chosen last', async () => {
    const { rerender } = mount();
    await shareButton();
    await fireEvent.click(choice(/^This and later versions/));
    await fireEvent.click(linkBox());
    await pick('Bob');
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await rerender({ open: true });
    await shareButton();
    expect(choice(/^This version/)).toBeChecked();
    expect(linkBox()).not.toBeChecked();
    expect(screen.queryByRole('button', { name: 'Remove Bob' })).toBeNull();
  });

  it('says so when no other computer could open it', async () => {
    api.getRelicShare.mockResolvedValue({ ...NOT_SHARED, this_computer_only: true });
    mount();
    expect(await screen.findByText(/opens on this computer only/)).toBeInTheDocument();
  });

  it('offers nothing while its file is gone', async () => {
    api.getRelicShare.mockResolvedValue({ ...NOT_SHARED, digest: null });
    mount();
    expect(await screen.findByText(/Ask Octo to save it again/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
  });
});

describe('a relic that is shared', () => {
  it('shows its link, what it serves and until when, and lets it be stopped', async () => {
    api.getRelicShare.mockResolvedValue(shared());
    const { props } = mount();
    expect(await screen.findByDisplayValue(ADDRESS)).toBeInTheDocument();
    expect(screen.getByText(/One version/)).toHaveTextContent('until');
    expect(screen.queryByText(/older than yours/)).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Stop sharing' }));
    expect(props.onStop).toHaveBeenCalledWith(relic);
  });

  it('with an older version offers the new one, which has to be looked at too', async () => {
    api.getRelicShare.mockResolvedValue({ ...shared({ older: true }), digest: 'd2' });
    mount();
    expect(await screen.findByText(/older than yours/)).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Share the new version' }));
    expect(api.shareRelic).not.toHaveBeenCalled();
    expect(screen.getByRole('link', { name: 'View source' })).toBeInTheDocument();
    expect(screen.getByText(/The link stays the same\./)).toBeInTheDocument();
    await fireEvent.click(await shareButton());
    expect(sent()).toEqual(choices({ digest: 'd2' }));
  });

  it('gets another reader without giving anybody the newer version', async () => {
    api.getRelicShare.mockResolvedValue({
      ...shared({ older: true, readers: [reader('bob')] }),
      digest: 'd2',
    });
    mount();
    await fireEvent.click(await screen.findByRole('button', { name: 'Change' }));
    // With the choice it explains, and gone once another is made.
    const field = within(screen.getByRole('group', { name: 'What is shared' }));
    expect(field.getByText(/Others keep the version you shared/)).toBeInTheDocument();
    await fireEvent.click(choice(/^This and later versions/));
    expect(screen.queryByText(/Others keep the version you shared/)).toBeNull();
    await fireEvent.click(choice(/^This version/));
    await pick('Carol');
    await fireEvent.click(await shareButton());
    expect(sent()).toEqual(choices({ users: ['bob', 'carol'] }));
  });

  it('that lets its readers have later versions sends the one there is now', async () => {
    api.getRelicShare.mockResolvedValue({ ...shared({ follows: true }), digest: 'd2' });
    mount();
    await fireEvent.click(await screen.findByRole('button', { name: 'Change' }));
    await fireEvent.click(choice(/^This version/));
    await fireEvent.click(await shareButton());
    expect(sent()).toEqual(choices({ digest: 'd2' }));
  });

  it('says what becomes of its link before it is turned off', async () => {
    api.getRelicShare.mockResolvedValue(shared({ readers: [reader('bob')] }));
    mount();
    await fireEvent.click(await screen.findByRole('button', { name: 'Change' }));
    expect(linkBox()).toBeChecked();
    expect(screen.getByText('The link stays the same.')).toBeInTheDocument();
    await fireEvent.click(linkBox());
    expect(screen.getByText('The link there is now stops working for good.')).toBeInTheDocument();
    await fireEvent.click(await shareButton());
    expect(sent()).toEqual(choices({ link: false, users: ['bob'] }));
  });

  it('says of each entry why it lets nobody in, and lets it be taken out', async () => {
    api.getRelicShare.mockResolvedValue(
      shared({
        by_link: false,
        address: null,
        readers: [
          reader('dave', 'user', 'disabled'),
          reader('family', 'group'),
          reader('team', 'group', 'left'),
          reader('club', 'group', 'archived'),
        ],
      }),
    );
    mount();
    const list = within(await screen.findByRole('group', { name: 'People and groups' }));
    expect(list.getAllByRole('listitem').map((item) => item.textContent?.trim())).toEqual([
      expect.stringMatching(/^Dave\s+Account disabled$/),
      'Family (group)',
      expect.stringMatching(/^Team \(group\)\s+You left this group$/),
      expect.stringMatching(/^Club \(group\)\s+Archived group$/),
    ]);
    await fireEvent.click(screen.getByRole('button', { name: 'Change' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Remove Team (group)' }));
    await fireEvent.click(await shareButton());
    expect(sent()).toEqual(choices({ link: false, users: ['dave'], groups: ['family', 'club'] }));
  });

  it('has no page address where the server has none, and says when its link cannot be shown', async () => {
    api.getRelicShare.mockResolvedValue({
      ...shared({ address: null, readers: [reader('bob')] }),
      page_address: null,
    });
    mount();
    expect(await screen.findByText(/cannot be shown again/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Copy/ })).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Change' }));
    expect(screen.getByText(/A new link replaces/)).toBeInTheDocument();
  });

  it('keeps sharing the saved entries it shares', async () => {
    api.getRelicShare.mockResolvedValue(shared({ together: true, readers: [reader('bob')] }));
    mount();
    await screen.findByDisplayValue(ADDRESS);
    expect(screen.queryByText(/is not shared/)).toBeNull();
    expect(
      screen.getByText('Everyone you picked sees and changes the same entries, also yours.'),
    ).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Change' }));
    expect(choice(/^Used together/)).toBeChecked();
    await fireEvent.click(await shareButton());
    expect(sent().entries).toBe('together');
  });

  it('is changed from what it is now', async () => {
    api.getRelicShare.mockResolvedValue(shared({ follows: true, expires_at: null }));
    mount();
    expect(await screen.findByText(/This and later versions/)).toHaveTextContent(
      'until you stop it',
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Change' }));
    expect(choice(/^This and later versions/)).toBeChecked();
    expect(choice('Until I stop it')).toBeChecked();
    await fireEvent.click(screen.getByRole('button', { name: 'Back' }));
    expect(screen.getByDisplayValue(ADDRESS)).toBeInTheDocument();
    expect(api.shareRelic).not.toHaveBeenCalled();
  });

  it('whose copy is lost says so, and any change shares the version there is now', async () => {
    api.getRelicShare.mockResolvedValue({ ...shared({ missing: true }), digest: 'd2' });
    mount();
    expect(await screen.findByText(/opens for nobody you shared it with/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Share again' })).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Change' }));
    await fireEvent.click(await shareButton());
    expect(sent()).toEqual(choices({ digest: 'd2' }));
  });
});

describe('what goes wrong', () => {
  it('is said, and can be tried again', async () => {
    api.getRelicShare.mockRejectedValueOnce(refusal(500));
    mount();
    expect(await screen.findByRole('alert')).toHaveTextContent('could not be loaded');
    await fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await shareButton();
  });

  it('is the relic gone, and the page reads its list again', async () => {
    api.getRelicShare.mockRejectedValue(refusal(404));
    const { props } = mount();
    expect(await screen.findByRole('alert')).toHaveTextContent('no longer exists');
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(props.onChanged).toHaveBeenCalled();
  });

  it('is a session that ended', async () => {
    api.getRelicShare.mockRejectedValue(new api.AuthError());
    const { props } = mount();
    await waitFor(() => expect(props.onAuthLost).toHaveBeenCalled());
  });

  it('leaves nothing of the link behind once the dialog is closed', async () => {
    api.getRelicShare.mockResolvedValue(shared());
    const { rerender } = mount();
    await screen.findByDisplayValue(ADDRESS);
    await fireEvent.click(screen.getByRole('button', { name: 'Done' }));
    api.getRelicShare.mockReturnValue(new Promise(() => {}));
    await rerender({ open: true });
    expect(await screen.findByText('Loading…')).toBeInTheDocument();
    expect(screen.queryByDisplayValue(ADDRESS)).toBeNull();
  });
});
