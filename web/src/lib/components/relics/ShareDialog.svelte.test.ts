/**
 * The Relics view's Share: the choices with their defaults, that what is shared
 * is the version the dialog was opened on, and what it says of a link there is.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { Relic, RelicShareState } from '$lib/api';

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

function shared(more: object = {}): RelicShareState {
  return {
    digest: 'd1',
    share: {
      follows: false,
      older: false,
      missing: false,
      expires_at: '2027-01-26T10:00:00Z',
      shared_at: '2026-12-27T10:00:00Z',
      address: ADDRESS,
      ...more,
    },
    this_computer_only: false,
  };
}
const NOT_SHARED: RelicShareState = { digest: 'd1', share: null, this_computer_only: false };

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
  it('shares nothing on open, and says what sharing means and offers a look', async () => {
    mount();
    await shareButton();
    expect(screen.getByText(/Anyone with the link can open it/)).toHaveTextContent(
      'What you saved in the page is not shared.',
    );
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
      screen.getByText('Whatever Octo saves here later is visible to everyone with the link.'),
    ).toBeInTheDocument();
    expect(api.shareRelic).not.toHaveBeenCalled();
  });

  it('shares the version it was opened on, as was chosen, and shows the link', async () => {
    const { props } = mount();
    await fireEvent.click(await shareButton());
    await waitFor(() => expect(screen.getByDisplayValue(ADDRESS)).toBeInTheDocument());
    expect(api.shareRelic).toHaveBeenCalledExactlyOnceWith(relic.id, 'd1', 'this', 30);
    expect(screen.getByRole('button', { name: 'Copy Link' })).toBeInTheDocument();
    expect(props.onChanged).toHaveBeenCalled();
  });

  it('takes later versions and no end only when they were chosen', async () => {
    mount();
    await shareButton();
    await fireEvent.click(choice(/^This and later versions/));
    await fireEvent.click(choice('Until I stop it'));
    await fireEvent.click(await shareButton());
    expect(api.shareRelic).toHaveBeenCalledExactlyOnceWith(relic.id, 'd1', 'later', null);
  });

  it('that was saved again is not shared unseen, and the next press is for the new version', async () => {
    api.shareRelic.mockRejectedValueOnce(refusal(409, 'Look at it again, then share it.'));
    mount();
    await shareButton();
    api.getRelicShare.mockResolvedValue({ ...NOT_SHARED, digest: 'd2' });
    await fireEvent.click(await shareButton());
    expect(await screen.findByRole('alert')).toHaveTextContent('Look at it again, then share it.');
    expect(api.shareRelic).toHaveBeenCalledTimes(1);
    expect(screen.queryByDisplayValue(ADDRESS)).toBeNull();
    await fireEvent.click(await shareButton());
    expect(api.shareRelic).toHaveBeenLastCalledWith(relic.id, 'd2', 'this', 30);
  });

  it('starts from the defaults each time it opens, whatever was chosen last', async () => {
    const { rerender } = mount();
    await shareButton();
    await fireEvent.click(choice(/^This and later versions/));
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await rerender({ open: true });
    await shareButton();
    expect(choice(/^This version/)).toBeChecked();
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
    expect(screen.getByText('The link stays the same.')).toBeInTheDocument();
    await fireEvent.click(await shareButton());
    expect(api.shareRelic).toHaveBeenCalledExactlyOnceWith(relic.id, 'd2', 'this', 30);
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

  it('whose copy is lost says the link opens nothing', async () => {
    api.getRelicShare.mockResolvedValue(shared({ missing: true }));
    mount();
    expect(await screen.findByText(/the link opens nothing/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Share again' })).toBeInTheDocument();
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
